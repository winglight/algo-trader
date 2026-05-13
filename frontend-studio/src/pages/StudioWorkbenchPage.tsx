import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import {
  fetchActiveWorkspace,
  fetchReleasePackages,
  fetchSpecDeployments,
  fetchWorkspaces,
  type StudioReleasePackageSummary,
  type StudioSpecDeploymentRecord,
  type StudioWorkspaceDetail,
  type StudioWorkspaceSummary
} from '@services/studioApi';
import { useAppDispatch, useAppSelector } from '@store/hooks';
import { setActiveView, type StudioView } from '@store/studioShellSlice';
import styles from './StudioWorkbenchPage.module.css';

const NAV_ITEMS: Array<{ key: StudioView; label: string; short: string }> = [
  { key: 'workspace', label: 'Workspace', short: 'WS' },
  { key: 'releases', label: 'Releases', short: 'RL' },
  { key: 'runtime', label: 'Runtime', short: 'RT' },
  { key: 'workflow-market', label: 'Workflow Market', short: 'WF' },
  { key: 'spec-market', label: 'SPEC Market', short: 'SP' }
];

const formatTime = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleString();
};

function StudioWorkbenchPage() {
  const dispatch = useAppDispatch();
  const activeView = useAppSelector((state) => state.studioShell.activeView);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [workspaces, setWorkspaces] = useState<StudioWorkspaceSummary[]>([]);
  const [workspace, setWorkspace] = useState<StudioWorkspaceDetail | null>(null);
  const [deployments, setDeployments] = useState<StudioSpecDeploymentRecord[]>([]);
  const [releasePackages, setReleasePackages] = useState<StudioReleasePackageSummary[]>([]);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError(null);
      try {
        const [workspaceListResponse, workspaceResponse, deploymentResponse, releaseResponse] = await Promise.all([
          fetchWorkspaces(),
          fetchActiveWorkspace(),
          fetchSpecDeployments(),
          fetchReleasePackages()
        ]);
        if (cancelled) {
          return;
        }
        setWorkspaces(workspaceListResponse.items);
        setWorkspace(workspaceResponse.workspace);
        setDeployments(deploymentResponse.items);
        setReleasePackages(releaseResponse.items);
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load Strategy Studio Cloud');
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    };
    void load();
    return () => {
      cancelled = true;
    };
  }, []);

  const latestDeployment = deployments[0] ?? null;

  const boardColumns = useMemo(() => {
    return {
      design: releasePackages.slice(0, 2),
      release: releasePackages.slice(0, 3),
      runtime: deployments.slice(0, 3)
    };
  }, [deployments, releasePackages]);

  return (
    <div className={styles.page}>
      <aside className={styles.rail}>
        <div className={styles.logo}>SS</div>
        <div className={styles.railNav}>
          {NAV_ITEMS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={clsx(styles.railButton, activeView === item.key && styles.railButtonActive)}
              onClick={() => dispatch(setActiveView(item.key))}
            >
              <strong>{item.short}</strong>
              <span>{item.label}</span>
            </button>
          ))}
        </div>
        <div className={styles.railBadge}>Marketplace Ready</div>
      </aside>

      <main className={styles.main}>
        <section className={styles.hero}>
          <div>
            <span className={styles.eyebrow}>Cloud Studio</span>
            <h1>Workflow-native Strategy SPEC studio with release distribution built in.</h1>
            <p>
              Layout follows a workflow canvas mindset instead of a form-heavy control panel. The current shell is
              already split for design, release, and runtime, while keeping clear expansion surfaces for Workflow
              Market and SPEC Market.
            </p>
          </div>
          <div className={styles.heroMetrics}>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Workspaces</div>
              <div className={styles.metricValue}>{workspaces.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Release Packages</div>
              <div className={styles.metricValue}>{releasePackages.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Deployments</div>
              <div className={styles.metricValue}>{deployments.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Active View</div>
              <div className={styles.metricValue}>{activeView === 'workspace' ? 'WS' : activeView.slice(0, 2).toUpperCase()}</div>
            </div>
          </div>
        </section>

        {error ? <div className={styles.errorBanner}>{error}</div> : null}

        <section className={styles.canvas}>
          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div className={styles.panelTitle}>Studio Flow Board</div>
              <span className={styles.pill}>n8n-inspired shell</span>
            </div>
            <div className={styles.board}>
              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Design</span>
                  <span>{boardColumns.design.length}</span>
                </div>
                <div className={styles.laneCards}>
                  {boardColumns.design.length ? (
                    boardColumns.design.map((item) => (
                      <article key={item.packageKey} className={styles.workflowCard}>
                        <strong>{item.workflowName}</strong>
                        <div>{item.workspaceName}</div>
                        <div className={styles.workflowMeta}>
                          <span>{item.latestVersionLabel}</span>
                          <span>{item.releaseCount} releases</span>
                        </div>
                      </article>
                    ))
                  ) : (
                    <div className={styles.empty}>{loading ? 'Loading design board...' : 'No published workflows yet.'}</div>
                  )}
                </div>
              </div>

              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Release</span>
                  <span>{boardColumns.release.length}</span>
                </div>
                <div className={styles.laneCards}>
                  {boardColumns.release.length ? (
                    boardColumns.release.map((item) => (
                      <article key={`${item.packageKey}-${item.latestVersionLabel}`} className={styles.workflowCard}>
                        <strong>{item.packageName}</strong>
                        <div>Publishable as local import/update package.</div>
                        <div className={styles.workflowMeta}>
                          <span>{item.latestVersionLabel}</span>
                          <span>{formatTime(item.publishedAt)}</span>
                        </div>
                      </article>
                    ))
                  ) : (
                    <div className={styles.empty}>{loading ? 'Loading releases...' : 'No release feed yet.'}</div>
                  )}
                </div>
              </div>

              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Runtime</span>
                  <span>{boardColumns.runtime.length}</span>
                </div>
                <div className={styles.laneCards}>
                  {boardColumns.runtime.length ? (
                    boardColumns.runtime.map((item) => (
                      <article key={item.deploymentId} className={styles.workflowCard}>
                        <strong>{item.workflowName}</strong>
                        <div>{item.specHash.slice(0, 12)}...</div>
                        <div className={styles.workflowMeta}>
                          <span>{item.versionLabel}</span>
                          <span>{item.schemaVersion}</span>
                        </div>
                      </article>
                    ))
                  ) : (
                    <div className={styles.empty}>{loading ? 'Loading runtime state...' : 'No deployments yet.'}</div>
                  )}
                </div>
              </div>
            </div>
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div className={styles.panelTitle}>Release Feed</div>
              <span className={styles.pill}>Cloud to Local</span>
            </div>
            <div className={styles.releaseList}>
              {releasePackages.length ? (
                releasePackages.map((item) => (
                  <article key={item.packageKey} className={styles.releaseItem}>
                    <div className={styles.releaseHeader}>
                      <div>
                        <strong>{item.packageName}</strong>
                        <div>{item.packageKey}</div>
                      </div>
                      <strong>{item.latestVersionLabel}</strong>
                    </div>
                    <div className={styles.releaseTags}>
                      <span>{item.workflowName}</span>
                      <span>{item.workspaceName}</span>
                      <span>{formatTime(item.publishedAt)}</span>
                    </div>
                  </article>
                ))
              ) : (
                <div className={styles.empty}>{loading ? 'Loading release packages...' : 'No release package published yet.'}</div>
              )}
            </div>
          </div>
        </section>
      </main>

      <aside className={styles.inspector}>
        <div className={styles.inspectorCard}>
          <h3>Selected Workspace</h3>
          {workspace ? (
            <div className={styles.dataList}>
              <div className={styles.dataRow}><span>Name</span><strong>{workspace.name}</strong></div>
              <div className={styles.dataRow}><span>Strategy</span><strong>{workspace.strategyName}</strong></div>
              <div className={styles.dataRow}><span>Workflow</span><strong>{workspace.selectedWorkflowId ?? '—'}</strong></div>
              <div className={styles.dataRow}><span>Spec Hash</span><strong>{workspace.strategySpecHash ?? '—'}</strong></div>
              <div className={styles.dataRow}><span>Updated</span><strong>{formatTime(workspace.strategySpecUpdatedAt)}</strong></div>
            </div>
          ) : (
            <div className={styles.empty}>{loading ? 'Loading workspace...' : 'No workspace selected.'}</div>
          )}
        </div>

        <div className={styles.inspectorCard}>
          <h3>Latest Deployment</h3>
          {latestDeployment ? (
            <div className={styles.dataList}>
              <div className={styles.dataRow}><span>Workflow</span><strong>{latestDeployment.workflowName}</strong></div>
              <div className={styles.dataRow}><span>Version</span><strong>{latestDeployment.versionLabel}</strong></div>
              <div className={styles.dataRow}><span>Schema</span><strong>{latestDeployment.schemaVersion}</strong></div>
              <div className={styles.dataRow}><span>Status</span><strong className={styles.statusOk}>Published</strong></div>
              <div className={styles.dataRow}><span>At</span><strong>{formatTime(latestDeployment.deployedAt)}</strong></div>
            </div>
          ) : (
            <div className={styles.empty}>{loading ? 'Loading deployment...' : 'No deployment yet.'}</div>
          )}
        </div>

        <div className={styles.inspectorCard}>
          <h3>Extension Surface</h3>
          <ul className={styles.roadmapList}>
            <li><strong>Workflow Market</strong><div className={styles.statusMuted}>Slot ready for preset discovery, install, and parameterization.</div></li>
            <li><strong>SPEC Market</strong><div className={styles.statusMuted}>Slot ready for curated package feeds and one-click local export/update.</div></li>
            <li><strong>Canvas Inspector</strong><div className={styles.statusMuted}>Right rail is already scoped to host node metadata, package audit, and runtime trace.</div></li>
          </ul>
        </div>
      </aside>
    </div>
  );
}

export default StudioWorkbenchPage;
