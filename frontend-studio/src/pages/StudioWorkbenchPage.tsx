import { useEffect, useMemo, useState } from 'react';
import clsx from 'clsx';
import {
  buildReleaseBundleUrl,
  createWorkflow,
  createWorkflowFromPreset,
  createWorkspace,
  debugRunNode,
  deploySpec,
  fetchArtifactChart,
  fetchArtifactPage,
  fetchArtifactPreview,
  fetchActiveWorkspace,
  fetchNodeRegistry,
  fetchPresets,
  fetchReleasePackages,
  fetchReleaseVersions,
  fetchRuntimeSummary,
  fetchSpecDeployments,
  fetchSpecSummary,
  fetchWorkflowDetail,
  fetchWorkflowRun,
  fetchWorkflowRunEvents,
  fetchWorkflowRunNodes,
  fetchWorkflows,
  fetchWorkspaces,
  resolveWorkflowBindings,
  runWorkflowAsync,
  saveWorkflow,
  selectWorkspace,
  validateWorkflow,
  type StudioArtifactChartResponse,
  type StudioArtifactPageResponse,
  type StudioArtifactPreviewResponse,
  type StudioNodeRegistryResponse,
  type StudioPresetSummary,
  type StudioReleasePackageSummary,
  type StudioReleaseVersionSummary,
  type StudioWorkflowBindingResolutionResponse,
  type StudioWorkflowDefinition,
  type StudioWorkflowDetailResponse,
  type StudioWorkflowNodeRun,
  type StudioWorkflowRunEvent,
  type StudioWorkflowRunState,
  type StudioWorkflowValidateResponse,
  type StudioRuntimeSummaryResponse,
  type StudioSpecDeploymentRecord,
  type StudioSpecSummaryResponse,
  type StudioWorkflowSummary,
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

const compactHash = (value?: string | null): string => {
  if (!value) {
    return '—';
  }
  return value.length > 18 ? `${value.slice(0, 12)}...${value.slice(-4)}` : value;
};

function StudioWorkbenchPage() {
  const dispatch = useAppDispatch();
  const activeView = useAppSelector((state) => state.studioShell.activeView);
  const [loading, setLoading] = useState(true);
  const [deploying, setDeploying] = useState(false);
  const [creatingWorkspace, setCreatingWorkspace] = useState(false);
  const [creatingWorkflow, setCreatingWorkflow] = useState(false);
  const [runningWorkflow, setRunningWorkflow] = useState(false);
  const [savingWorkflow, setSavingWorkflow] = useState(false);
  const [debuggingNode, setDebuggingNode] = useState(false);
  const [installingPresetId, setInstallingPresetId] = useState<string | null>(null);
  const [selectingWorkspaceId, setSelectingWorkspaceId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [deployNote, setDeployNote] = useState('');
  const [newWorkspaceName, setNewWorkspaceName] = useState('');
  const [newWorkflowName, setNewWorkflowName] = useState('');
  const [newWorkflowDescription, setNewWorkflowDescription] = useState('');
  const [workspaces, setWorkspaces] = useState<StudioWorkspaceSummary[]>([]);
  const [workspace, setWorkspace] = useState<StudioWorkspaceDetail | null>(null);
  const [workflows, setWorkflows] = useState<StudioWorkflowSummary[]>([]);
  const [selectedWorkflowEditorId, setSelectedWorkflowEditorId] = useState<string | null>(null);
  const [workflowDetail, setWorkflowDetail] = useState<StudioWorkflowDetailResponse | null>(null);
  const [workflowDraft, setWorkflowDraft] = useState<StudioWorkflowDefinition | null>(null);
  const [selectedEditorNodeId, setSelectedEditorNodeId] = useState<string | null>(null);
  const [nodeConfigText, setNodeConfigText] = useState('{}');
  const [nodeRegistry, setNodeRegistry] = useState<StudioNodeRegistryResponse['items']>([]);
  const [bindingResolution, setBindingResolution] = useState<StudioWorkflowBindingResolutionResponse | null>(null);
  const [validationResult, setValidationResult] = useState<StudioWorkflowValidateResponse | null>(null);
  const [nodeDebugResult, setNodeDebugResult] = useState<StudioWorkflowNodeRun | null>(null);
  const [presets, setPresets] = useState<StudioPresetSummary[]>([]);
  const [specSummary, setSpecSummary] = useState<StudioSpecSummaryResponse | null>(null);
  const [runtimeSummary, setRuntimeSummary] = useState<StudioRuntimeSummaryResponse | null>(null);
  const [workflowRun, setWorkflowRun] = useState<StudioWorkflowRunState | null>(null);
  const [runNodes, setRunNodes] = useState<StudioWorkflowNodeRun[]>([]);
  const [runEvents, setRunEvents] = useState<StudioWorkflowRunEvent[]>([]);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [artifactPreview, setArtifactPreview] = useState<StudioArtifactPreviewResponse | null>(null);
  const [artifactPage, setArtifactPage] = useState<StudioArtifactPageResponse | null>(null);
  const [artifactChart, setArtifactChart] = useState<StudioArtifactChartResponse | null>(null);
  const [deployments, setDeployments] = useState<StudioSpecDeploymentRecord[]>([]);
  const [releasePackages, setReleasePackages] = useState<StudioReleasePackageSummary[]>([]);
  const [selectedPackageKey, setSelectedPackageKey] = useState<string | null>(null);
  const [releaseVersions, setReleaseVersions] = useState<StudioReleaseVersionSummary[]>([]);
  const selectedWorkflowId = workspace?.selectedWorkflowId ?? null;
  const selectedWorkspaceId = workspace?.workspaceId ?? null;

  const refreshDashboard = async (targetWorkspaceId?: string | null) => {
    const nextWorkspaceId = targetWorkspaceId ?? selectedWorkspaceId;
    const [workspaceListResponse, workspaceResponse, workflowResponse, releaseResponse, presetResponse] = await Promise.all([
      fetchWorkspaces(),
      nextWorkspaceId ? selectWorkspace(nextWorkspaceId) : fetchActiveWorkspace(),
      fetchWorkflows(),
      fetchReleasePackages(),
      fetchPresets()
    ]);
    const effectiveWorkspace = workspaceResponse.workspace;
    const effectiveWorkflowId = effectiveWorkspace.selectedWorkflowId ?? null;
    const [specResponse, deploymentResponse, runtimeResponse] = await Promise.all([
      fetchSpecSummary({
        workspaceId: effectiveWorkspace.workspaceId,
        workflowId: effectiveWorkflowId
      }),
      fetchSpecDeployments({
        workspaceId: effectiveWorkspace.workspaceId,
        workflowId: effectiveWorkflowId
      }),
      fetchRuntimeSummary({
        workspaceId: effectiveWorkspace.workspaceId,
        workflowId: effectiveWorkflowId
      })
    ]);

    setWorkspaces(workspaceListResponse.items);
    setWorkspace(effectiveWorkspace);
    setWorkflows(workflowResponse.items.filter((item) => item.sourceWorkspaceId === effectiveWorkspace.workspaceId));
    setSelectedWorkflowEditorId(effectiveWorkflowId);
    setPresets(presetResponse.items);
    setSpecSummary(specResponse);
    setRuntimeSummary(runtimeResponse);
    setDeployments(deploymentResponse.items);
    setReleasePackages(releaseResponse.items);

    const defaultPackageKey =
      releaseResponse.items.find(
        (item) => item.workspaceId === effectiveWorkspace.workspaceId && item.workflowId === effectiveWorkflowId
      )?.packageKey ??
      releaseResponse.items[0]?.packageKey ??
      null;
    setSelectedPackageKey(defaultPackageKey);
  };

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError(null);
      try {
        await refreshDashboard(null);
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

  useEffect(() => {
    let cancelled = false;
    const loadVersions = async () => {
      if (!selectedPackageKey) {
        setReleaseVersions([]);
        return;
      }
      try {
        const response = await fetchReleaseVersions(selectedPackageKey);
        if (!cancelled) {
          setReleaseVersions(response.items);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load release versions');
        }
      }
    };
    void loadVersions();
    return () => {
      cancelled = true;
    };
  }, [selectedPackageKey]);

  useEffect(() => {
    let cancelled = false;
    const loadEditorContext = async () => {
      if (!selectedWorkflowEditorId) {
        setWorkflowDetail(null);
        setWorkflowDraft(null);
        setNodeRegistry([]);
        return;
      }
      try {
        const [workflowResponse, registryResponse] = await Promise.all([
          fetchWorkflowDetail(selectedWorkflowEditorId),
          fetchNodeRegistry()
        ]);
        if (!cancelled) {
          setWorkflowDetail(workflowResponse);
          setWorkflowDraft(workflowResponse.workflow);
          setSelectedEditorNodeId(workflowResponse.workflow.nodes[0]?.nodeId ?? null);
          setNodeRegistry(registryResponse.items);
          setBindingResolution(null);
          setValidationResult(null);
          setNodeDebugResult(null);
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow editor context');
        }
      }
    };
    void loadEditorContext();
    return () => {
      cancelled = true;
    };
  }, [selectedWorkflowEditorId]);

  useEffect(() => {
    if (!workflowDraft || !selectedEditorNodeId) {
      setNodeConfigText('{}');
      return;
    }
    const node = workflowDraft.nodes.find((item) => item.nodeId === selectedEditorNodeId);
    setNodeConfigText(JSON.stringify(node?.config ?? {}, null, 2));
  }, [workflowDraft, selectedEditorNodeId]);

  useEffect(() => {
    if (!workflowRun) {
      return;
    }
    if (workflowRun.status !== 'queued' && workflowRun.status !== 'running') {
      return;
    }
    let cancelled = false;
    const interval = window.setInterval(async () => {
      try {
        const refreshed = await fetchWorkflowRun(workflowRun.runId);
        if (!cancelled) {
          setWorkflowRun(refreshed);
        }
      } catch {
        window.clearInterval(interval);
      }
    }, 1500);
    return () => {
      cancelled = true;
      window.clearInterval(interval);
    };
  }, [workflowRun]);

  useEffect(() => {
    let cancelled = false;
    const loadRunDetails = async () => {
      if (!workflowRun?.runId) {
        setRunNodes([]);
        setRunEvents([]);
        return;
      }
      try {
        const [nodesResponse, eventsResponse] = await Promise.all([
          fetchWorkflowRunNodes(workflowRun.runId),
          fetchWorkflowRunEvents(workflowRun.runId)
        ]);
        if (!cancelled) {
          setRunNodes(nodesResponse.items);
          setRunEvents(eventsResponse.items);
          if (!selectedNodeId && nodesResponse.items[0]) {
            setSelectedNodeId(nodesResponse.items[0].nodeId);
          }
        }
      } catch (loadError) {
        if (!cancelled) {
          setError(loadError instanceof Error ? loadError.message : 'Failed to load workflow run details');
        }
      }
    };
    void loadRunDetails();
    return () => {
      cancelled = true;
    };
  }, [workflowRun?.runId, workflowRun?.status, selectedNodeId]);

  useEffect(() => {
    let cancelled = false;
    const loadArtifact = async () => {
      if (!workflowRun?.runId || !selectedNodeId) {
        setArtifactPreview(null);
        setArtifactPage(null);
        setArtifactChart(null);
        return;
      }
      const artifactId = `${workflowRun.runId}:${selectedNodeId}:output`;
      try {
        const [previewResponse, pageResponse, chartResponse] = await Promise.all([
          fetchArtifactPreview(artifactId),
          fetchArtifactPage(artifactId),
          fetchArtifactChart(artifactId)
        ]);
        if (!cancelled) {
          setArtifactPreview(previewResponse);
          setArtifactPage(pageResponse);
          setArtifactChart(chartResponse);
        }
      } catch {
        if (!cancelled) {
          setArtifactPreview(null);
          setArtifactPage(null);
          setArtifactChart(null);
        }
      }
    };
    void loadArtifact();
    return () => {
      cancelled = true;
    };
  }, [workflowRun?.runId, selectedNodeId]);

  const handleSelectWorkspace = async (workspaceId: string) => {
    setSelectingWorkspaceId(workspaceId);
    setError(null);
    try {
      await refreshDashboard(workspaceId);
    } catch (selectError) {
      setError(selectError instanceof Error ? selectError.message : 'Failed to switch workspace');
    } finally {
      setSelectingWorkspaceId(null);
    }
  };

  const handleCreateWorkspace = async () => {
    setCreatingWorkspace(true);
    setError(null);
    try {
      const response = await createWorkspace({
        name: newWorkspaceName.trim() || null,
        strategyName: newWorkspaceName.trim() || null
      });
      setNewWorkspaceName('');
      await refreshDashboard(response.workspace.workspaceId);
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : 'Failed to create workspace');
    } finally {
      setCreatingWorkspace(false);
    }
  };

  const handleCreateWorkflow = async () => {
    setCreatingWorkflow(true);
    setError(null);
    try {
      const response = await createWorkflow({
        name: newWorkflowName.trim() || null,
        description: newWorkflowDescription.trim() || null,
        category: 'signal'
      });
      setNewWorkflowName('');
      setNewWorkflowDescription('');
      await refreshDashboard(response.sourceWorkspaceId);
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : 'Failed to create workflow');
    } finally {
      setCreatingWorkflow(false);
    }
  };

  const handleInstallPreset = async (presetId: string) => {
    if (!selectedWorkspaceId) {
      return;
    }
    setInstallingPresetId(presetId);
    setError(null);
    try {
      await createWorkflowFromPreset({
        presetId,
        workspaceId: selectedWorkspaceId
      });
      await refreshDashboard(selectedWorkspaceId);
    } catch (installError) {
      setError(installError instanceof Error ? installError.message : 'Failed to install preset');
    } finally {
      setInstallingPresetId(null);
    }
  };

  const handleDeploy = async () => {
    setDeploying(true);
    setError(null);
    try {
      await deploySpec({
        workflowId: selectedWorkflowId,
        changeNote: deployNote.trim() || null
      });
      setDeployNote('');
      await refreshDashboard(selectedWorkspaceId);
    } catch (deployError) {
      setError(deployError instanceof Error ? deployError.message : 'Failed to publish SPEC release');
    } finally {
      setDeploying(false);
    }
  };

  const handleWorkflowFieldChange = (field: 'name' | 'description', value: string) => {
    if (!workflowDraft) {
      return;
    }
    setWorkflowDraft({
      ...workflowDraft,
      [field]: value
    });
  };

  const handleExecutionProfileChange = (field: 'symbol' | 'timeframe' | 'duration', value: string) => {
    if (!workflowDraft) {
      return;
    }
    setWorkflowDraft({
      ...workflowDraft,
      executionProfile: {
        ...workflowDraft.executionProfile,
        [field]: value
      }
    });
  };

  const handleApplyNodeConfig = () => {
    if (!workflowDraft || !selectedEditorNodeId) {
      return;
    }
    try {
      const parsed = JSON.parse(nodeConfigText) as Record<string, unknown>;
      setWorkflowDraft({
        ...workflowDraft,
        nodes: workflowDraft.nodes.map((node) =>
          node.nodeId === selectedEditorNodeId
            ? {
                ...node,
                config: parsed
              }
            : node
        )
      });
      setError(null);
    } catch (parseError) {
      setError(parseError instanceof Error ? parseError.message : 'Invalid node config JSON');
    }
  };

  const handleSaveWorkflow = async () => {
    if (!workflowDraft || !selectedWorkflowEditorId || !workflowDetail) {
      return;
    }
    setSavingWorkflow(true);
    setError(null);
    try {
      const response = await saveWorkflow(selectedWorkflowEditorId, {
        workflow: workflowDraft,
        sourceWorkspaceId: workflowDetail.sourceWorkspaceId
      });
      setWorkflowDetail(response);
      setWorkflowDraft(response.workflow);
      await refreshDashboard(response.sourceWorkspaceId);
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Failed to save workflow');
    } finally {
      setSavingWorkflow(false);
    }
  };

  const handleValidateWorkflow = async () => {
    if (!workflowDraft || !selectedWorkflowEditorId) {
      return;
    }
    setError(null);
    try {
      const response = await validateWorkflow(selectedWorkflowEditorId, { workflow: workflowDraft });
      setValidationResult(response);
    } catch (validateError) {
      setError(validateError instanceof Error ? validateError.message : 'Failed to validate workflow');
    }
  };

  const handleResolveBindings = async () => {
    if (!workflowDraft || !selectedWorkflowEditorId) {
      return;
    }
    setError(null);
    try {
      const response = await resolveWorkflowBindings(selectedWorkflowEditorId, { workflow: workflowDraft });
      setBindingResolution(response);
    } catch (resolveError) {
      setError(resolveError instanceof Error ? resolveError.message : 'Failed to resolve workflow bindings');
    }
  };

  const handleDebugNode = async () => {
    if (!workflowDraft || !selectedEditorNodeId) {
      return;
    }
    const node = workflowDraft.nodes.find((item) => item.nodeId === selectedEditorNodeId);
    if (!node) {
      return;
    }
    setDebuggingNode(true);
    setError(null);
    try {
      const response = await debugRunNode(node.type, {
        config: node.config,
        resolvedInputs: {},
        runtimeMode: workflowDraft.executionProfile.mode,
        workflowId: workflowDraft.workflowId,
        variables: {}
      });
      setNodeDebugResult(response);
    } catch (debugError) {
      setError(debugError instanceof Error ? debugError.message : 'Failed to debug node');
    } finally {
      setDebuggingNode(false);
    }
  };

  const handleRunWorkflow = async () => {
    if (!selectedWorkflowId) {
      return;
    }
    setRunningWorkflow(true);
    setError(null);
    try {
      const response = await runWorkflowAsync({
        workflowId: selectedWorkflowId,
        inputs: {},
        variables: {}
      });
      setWorkflowRun(response.run);
      setSelectedNodeId(null);
    } catch (runError) {
      setError(runError instanceof Error ? runError.message : 'Failed to run workflow');
    } finally {
      setRunningWorkflow(false);
    }
  };

  const selectedReleasePackage = useMemo(
    () => releasePackages.find((item) => item.packageKey === selectedPackageKey) ?? null,
    [releasePackages, selectedPackageKey]
  );

  const latestDeployment = deployments[0] ?? null;
  const latestReleaseVersion = releaseVersions[0] ?? null;
  const workflowStats = useMemo(() => {
    const publishableCount = workflows.filter((item) => item.publishable).length;
    const onlineCount = workflows.filter((item) => item.online).length;
    return { publishableCount, onlineCount };
  }, [workflows]);

  return (
    <div className={styles.page}>
      <div className={styles.backdrop} />

      <aside className={styles.rail}>
        <div className={styles.logo}>S</div>
        <div className={styles.railTitle}>Studio</div>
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
        <div className={styles.railBadge}>BroYu Series</div>
      </aside>

      <main className={styles.main}>
        <header className={styles.headerBar}>
          <div>
            <div className={styles.brandLine}>BroYu Studio / Strategy Studio Cloud</div>
            <h1 className={styles.headerTitle}>Workflow-native SPEC design, release, runtime, and preset market control.</h1>
          </div>
          <div className={styles.headerMeta}>
            <span>Data-driven</span>
            <span>Builder-focused</span>
            <span>Independent</span>
          </div>
        </header>

        <section className={styles.hero}>
          <div className={styles.heroCopy}>
            <span className={styles.eyebrow}>Product Workspace</span>
            <h2>One cloud console for authoring workflows, publishing SPEC packages, installing presets, and feeding local runtimes.</h2>
            <p>
              Workspace state, workflow inventory, preset market, SPEC summary, deployments, release package feed, and release versions are all wired to live `strategy_studio_service` APIs.
            </p>
            <div className={styles.heroActions}>
              <input
                value={deployNote}
                onChange={(event) => setDeployNote(event.target.value)}
                className={styles.deployInput}
                placeholder="Release note for this SPEC publish"
              />
              <button
                type="button"
                className={styles.primaryButton}
                onClick={handleDeploy}
                disabled={deploying || !selectedWorkflowId}
              >
                {deploying ? 'Publishing...' : 'Publish SPEC Release'}
              </button>
              <button
                type="button"
                className={styles.secondaryButton}
                onClick={handleRunWorkflow}
                disabled={runningWorkflow || !selectedWorkflowId}
              >
                {runningWorkflow ? 'Queueing Run...' : 'Run Workflow'}
              </button>
            </div>
          </div>

          <div className={styles.heroMetrics}>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Workspaces</div>
              <div className={styles.metricValue}>{workspaces.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Workflows</div>
              <div className={styles.metricValue}>{workflows.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Presets</div>
              <div className={styles.metricValue}>{presets.length}</div>
            </div>
            <div className={styles.metricCard}>
              <div className={styles.metricLabel}>Latest Release</div>
              <div className={styles.metricValue}>{latestDeployment?.versionLabel ?? '—'}</div>
            </div>
          </div>
        </section>

        {error ? <div className={styles.errorBanner}>{error}</div> : null}

        <section className={styles.topGrid}>
          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Workspace rail</div>
                <div className={styles.panelTitle}>Cloud Workspaces</div>
              </div>
              <span className={styles.pill}>{selectedWorkspaceId ?? 'No selection'}</span>
            </div>
            <div className={styles.inlineForm}>
              <input
                value={newWorkspaceName}
                onChange={(event) => setNewWorkspaceName(event.target.value)}
                className={styles.formInput}
                placeholder="New workspace name"
              />
              <button type="button" className={styles.secondaryButton} onClick={handleCreateWorkspace} disabled={creatingWorkspace}>
                {creatingWorkspace ? 'Creating...' : 'Create'}
              </button>
            </div>
            <div className={styles.workspaceList}>
              {workspaces.map((item) => (
                <button
                  key={item.workspaceId}
                  type="button"
                  className={clsx(styles.workspaceCard, item.workspaceId === selectedWorkspaceId && styles.workspaceCardActive)}
                  onClick={() => void handleSelectWorkspace(item.workspaceId)}
                  disabled={selectingWorkspaceId === item.workspaceId}
                >
                  <div className={styles.workspaceCardHeader}>
                    <strong>{item.name}</strong>
                    <span className={item.online ? styles.statusOnline : styles.statusMuted}>{item.online ? 'Online' : 'Idle'}</span>
                  </div>
                  <div className={styles.workspaceCardMeta}>{item.strategyName}</div>
                  <div className={styles.workspaceCardMeta}>{formatTime(item.updatedAt)}</div>
                </button>
              ))}
              {!workspaces.length ? <div className={styles.empty}>{loading ? 'Loading workspaces...' : 'No workspaces found.'}</div> : null}
            </div>
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Workflow lane</div>
                <div className={styles.panelTitle}>Selected Workspace Workflows</div>
              </div>
              <span className={styles.pill}>{workflowStats.onlineCount} online</span>
            </div>
            <div className={styles.inlineForm}>
              <input
                value={newWorkflowName}
                onChange={(event) => setNewWorkflowName(event.target.value)}
                className={styles.formInput}
                placeholder="New workflow name"
              />
              <input
                value={newWorkflowDescription}
                onChange={(event) => setNewWorkflowDescription(event.target.value)}
                className={styles.formInput}
                placeholder="Short description"
              />
              <button type="button" className={styles.secondaryButton} onClick={handleCreateWorkflow} disabled={creatingWorkflow}>
                {creatingWorkflow ? 'Creating...' : 'Add Workflow'}
              </button>
            </div>
            <div className={styles.workflowList}>
              {workflows.map((item) => (
                <article key={item.workflowId} className={styles.workflowCard}>
                  <div className={styles.workflowCardHeader}>
                    <strong>{item.name}</strong>
                    <span className={clsx(styles.tag, item.publishable ? styles.tagInfo : styles.tagMuted)}>
                      {item.publishable ? 'Publishable' : 'Draft only'}
                    </span>
                  </div>
                  <div className={styles.workflowDescription}>{item.description || 'No description provided.'}</div>
                  <div className={styles.workflowMeta}>
                    <span>{item.workflowId}</span>
                    <span>{item.category ?? 'general'}</span>
                    <span>{item.status ?? 'draft'}</span>
                  </div>
                </article>
              ))}
              {!workflows.length ? <div className={styles.empty}>{loading ? 'Loading workflows...' : 'No workflow in this workspace.'}</div> : null}
            </div>
          </div>
        </section>

        <section className={styles.middleGrid}>
          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Editor</div>
                <div className={styles.panelTitle}>Workflow Editor</div>
              </div>
              <span className={styles.pill}>{selectedWorkflowEditorId ?? 'No workflow'}</span>
            </div>
            {workflowDraft ? (
              <>
                <div className={styles.inlineForm}>
                  <select
                    className={styles.formInput}
                    value={selectedWorkflowEditorId ?? ''}
                    onChange={(event) => setSelectedWorkflowEditorId(event.target.value || null)}
                  >
                    {workflows.map((item) => (
                      <option key={item.workflowId} value={item.workflowId}>
                        {item.name}
                      </option>
                    ))}
                  </select>
                </div>
                <div className={styles.editorGrid}>
                  <input
                    className={styles.formInput}
                    value={workflowDraft.name}
                    onChange={(event) => handleWorkflowFieldChange('name', event.target.value)}
                    placeholder="Workflow name"
                  />
                  <input
                    className={styles.formInput}
                    value={workflowDraft.description ?? ''}
                    onChange={(event) => handleWorkflowFieldChange('description', event.target.value)}
                    placeholder="Workflow description"
                  />
                  <input
                    className={styles.formInput}
                    value={workflowDraft.executionProfile.symbol ?? ''}
                    onChange={(event) => handleExecutionProfileChange('symbol', event.target.value)}
                    placeholder="Primary symbol"
                  />
                  <input
                    className={styles.formInput}
                    value={workflowDraft.executionProfile.timeframe ?? ''}
                    onChange={(event) => handleExecutionProfileChange('timeframe', event.target.value)}
                    placeholder="Timeframe"
                  />
                  <input
                    className={styles.formInput}
                    value={workflowDraft.executionProfile.duration ?? ''}
                    onChange={(event) => handleExecutionProfileChange('duration', event.target.value)}
                    placeholder="Duration"
                  />
                  <select
                    className={styles.formInput}
                    value={selectedEditorNodeId ?? ''}
                    onChange={(event) => setSelectedEditorNodeId(event.target.value || null)}
                  >
                    {workflowDraft.nodes.map((node) => (
                      <option key={node.nodeId} value={node.nodeId}>
                        {node.nodeId} / {node.title}
                      </option>
                    ))}
                  </select>
                </div>
                <div className={styles.nodeRegistryMeta}>
                  {selectedEditorNodeId ? (
                    (() => {
                      const currentNode = workflowDraft.nodes.find((item) => item.nodeId === selectedEditorNodeId);
                      const definition = nodeRegistry.find((item) => item.nodeType === currentNode?.type);
                      return (
                        <>
                          <span>{currentNode?.type ?? '—'}</span>
                          <span>{definition?.category ?? 'uncategorized'}</span>
                          <span>{definition?.inputKeys.join(', ') || 'no inputs'}</span>
                        </>
                      );
                    })()
                  ) : (
                    <span>No node selected</span>
                  )}
                </div>
                <textarea
                  className={styles.configEditor}
                  value={nodeConfigText}
                  onChange={(event) => setNodeConfigText(event.target.value)}
                  spellCheck={false}
                />
                <div className={styles.cardActions}>
                  <button type="button" className={styles.secondaryButton} onClick={handleApplyNodeConfig}>
                    Apply Node Config
                  </button>
                  <button type="button" className={styles.secondaryButton} onClick={handleValidateWorkflow}>
                    Validate
                  </button>
                  <button type="button" className={styles.secondaryButton} onClick={handleResolveBindings}>
                    Resolve Bindings
                  </button>
                  <button type="button" className={styles.secondaryButton} onClick={handleSaveWorkflow} disabled={savingWorkflow}>
                    {savingWorkflow ? 'Saving...' : 'Save Workflow'}
                  </button>
                </div>
              </>
            ) : (
              <div className={styles.empty}>Select a workflow to edit structure and node config.</div>
            )}
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Workflow Market</div>
                <div className={styles.panelTitle}>Preset Catalog</div>
              </div>
              <span className={styles.pill}>{presets.length} presets</span>
            </div>
            <div className={styles.workflowList}>
              {presets.map((item) => (
                <article key={item.presetId} className={styles.workflowCard}>
                  <div className={styles.workflowCardHeader}>
                    <strong>{item.name}</strong>
                    <span className={clsx(styles.tag, styles.tagInfo)}>{item.version}</span>
                  </div>
                  <div className={styles.workflowDescription}>{item.description || 'No preset description provided.'}</div>
                  <div className={styles.workflowMeta}>
                    <span>{item.category ?? 'general'}</span>
                    <span>{item.installCount} installs</span>
                    <span>{item.status}</span>
                  </div>
                  <div className={styles.cardActions}>
                    <button
                      type="button"
                      className={styles.secondaryButton}
                      onClick={() => void handleInstallPreset(item.presetId)}
                      disabled={!selectedWorkspaceId || installingPresetId === item.presetId}
                    >
                      {installingPresetId === item.presetId ? 'Installing...' : 'Install to Workspace'}
                    </button>
                  </div>
                </article>
              ))}
              {!presets.length ? <div className={styles.empty}>{loading ? 'Loading presets...' : 'No presets available.'}</div> : null}
            </div>
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>SPEC Market</div>
                <div className={styles.panelTitle}>Release Packages</div>
              </div>
              <span className={styles.pill}>{releasePackages.length} packages</span>
            </div>
            <div className={styles.releaseList}>
              {releasePackages.map((item) => (
                <button
                  key={item.packageKey}
                  type="button"
                  className={clsx(styles.releaseItem, selectedPackageKey === item.packageKey && styles.stackCardActive)}
                  onClick={() => setSelectedPackageKey(item.packageKey)}
                >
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
                    <span>{item.releaseCount} releases</span>
                  </div>
                </button>
              ))}
              {!releasePackages.length ? <div className={styles.empty}>{loading ? 'Loading release packages...' : 'No release package published yet.'}</div> : null}
            </div>
          </div>
        </section>

        <section className={styles.boardSection}>
          <div className={styles.panelWide}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>n8n-inspired board</div>
                <div className={styles.panelTitle}>Design / Release / Runtime</div>
              </div>
              <span className={styles.pill}>Workflow + SPEC Market online</span>
            </div>

            <div className={styles.board}>
              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Design</span>
                  <strong>{specSummary?.nodes.length ?? 0}</strong>
                </div>
                <div className={styles.laneCards}>
                  {specSummary?.nodes.map((node) => (
                    <article key={node.nodeId} className={styles.boardCard}>
                      <strong>{node.title}</strong>
                      <div>{node.nodeType}</div>
                      <div className={styles.workflowMeta}>
                        <span>{node.outputObjectType}</span>
                        <span>{node.inputKeys.length} inputs</span>
                      </div>
                    </article>
                  ))}
                  {!specSummary?.nodes.length ? <div className={styles.empty}>No SPEC nodes available.</div> : null}
                </div>
              </div>

              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Release</span>
                  <strong>{releaseVersions.length}</strong>
                </div>
                <div className={styles.laneCards}>
                  {releaseVersions.map((item) => (
                    <article key={`${item.packageKey}-${item.versionLabel}`} className={styles.boardCard}>
                      <strong>{item.versionLabel}</strong>
                      <div>{compactHash(item.specHash)}</div>
                      <div className={styles.workflowMeta}>
                        <span>{item.schemaVersion}</span>
                        <span>{formatTime(item.publishedAt)}</span>
                      </div>
                      <div className={styles.cardActions}>
                        <a
                          className={styles.linkButton}
                          href={buildReleaseBundleUrl(item.packageKey, item.versionLabel)}
                          target="_blank"
                          rel="noreferrer"
                        >
                          Download Bundle
                        </a>
                      </div>
                    </article>
                  ))}
                  {!releaseVersions.length ? <div className={styles.empty}>{loading ? 'Loading releases...' : 'No release version yet.'}</div> : null}
                </div>
              </div>

              <div className={styles.lane}>
                <div className={styles.laneTitle}>
                  <span>Runtime</span>
                  <strong>{runtimeSummary?.objectSummaries.length ?? 0}</strong>
                </div>
                <div className={styles.laneCards}>
                  {runtimeSummary?.objectSummaries.map((item) => (
                    <article key={`${item.nodeId}-${item.objectType}`} className={styles.boardCard}>
                      <strong>{item.nodeId}</strong>
                      <div>{item.objectType}</div>
                      <div className={styles.workflowMeta}>
                        <span>{item.nodeType}</span>
                        <span>{item.status}</span>
                      </div>
                    </article>
                  ))}
                  {!runtimeSummary?.objectSummaries.length ? <div className={styles.empty}>No runtime object summary yet.</div> : null}
                </div>
              </div>
            </div>
          </div>
        </section>

        <section className={styles.middleGrid}>
          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Execution</div>
                <div className={styles.panelTitle}>Workflow Run Timeline</div>
              </div>
              <span className={styles.pill}>{workflowRun?.status ?? 'No run'}</span>
            </div>
            {workflowRun ? (
              <>
                <div className={styles.dataList}>
                  <div className={styles.dataRow}><span>Run ID</span><strong>{workflowRun.runId}</strong></div>
                  <div className={styles.dataRow}><span>Started</span><strong>{formatTime(workflowRun.startedAt)}</strong></div>
                  <div className={styles.dataRow}><span>Finished</span><strong>{formatTime(workflowRun.finishedAt)}</strong></div>
                </div>
                <div className={styles.timelineList}>
                  {runEvents.map((item, index) => (
                    <div key={`${item.runId}-${item.kind}-${index}`} className={styles.timelineItem}>
                      <strong>{item.kind}</strong>
                      <span>{item.nodeId ?? item.workflowId ?? 'workflow'}</span>
                      <span>{item.status ?? 'event'}</span>
                      <span>{formatTime(item.timestamp)}</span>
                    </div>
                  ))}
                  {!runEvents.length ? <div className={styles.empty}>No workflow events captured yet.</div> : null}
                </div>
              </>
            ) : (
              <div className={styles.empty}>Run a workflow to inspect status and event timeline.</div>
            )}
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Artifacts</div>
                <div className={styles.panelTitle}>Node Outputs</div>
              </div>
              <span className={styles.pill}>{selectedNodeId ?? 'No node'}</span>
            </div>
            <div className={styles.nodePicker}>
              {runNodes.map((node) => (
                <button
                  key={node.nodeId}
                  type="button"
                  className={clsx(styles.nodePill, selectedNodeId === node.nodeId && styles.nodePillActive)}
                  onClick={() => setSelectedNodeId(node.nodeId)}
                >
                  {node.nodeId}
                </button>
              ))}
            </div>
            {artifactPreview ? (
              <>
                <div className={styles.dataList}>
                  <div className={styles.dataRow}><span>Artifact Type</span><strong>{artifactPreview.type}</strong></div>
                  <div className={styles.dataRow}><span>Row Count</span><strong>{artifactPage?.total ?? 0}</strong></div>
                  <div className={styles.dataRow}><span>Chart Type</span><strong>{String(artifactChart?.chart?.chartType ?? '—')}</strong></div>
                </div>
                <div className={styles.previewBlock}>
                  <pre>{JSON.stringify(artifactPreview.preview, null, 2)}</pre>
                </div>
                {artifactPage?.rows.length ? (
                  <div className={styles.tableWrap}>
                    <table className={styles.dataTable}>
                      <thead>
                        <tr>
                          {artifactPage.columns.map((column) => (
                            <th key={column}>{column}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {artifactPage.rows.slice(0, 5).map((row, rowIndex) => (
                          <tr key={rowIndex}>
                            {artifactPage.columns.map((column) => (
                              <td key={`${rowIndex}-${column}`}>{typeof row[column] === 'object' ? JSON.stringify(row[column]) : String(row[column] ?? '')}</td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </>
            ) : (
              <div className={styles.empty}>Select a completed node output to inspect artifact preview.</div>
            )}
          </div>
        </section>

        <section className={styles.middleGrid}>
          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Node Debug</div>
                <div className={styles.panelTitle}>Single Node Debug Run</div>
              </div>
              <span className={styles.pill}>{selectedEditorNodeId ?? 'No node'}</span>
            </div>
            <div className={styles.cardActions}>
              <button type="button" className={styles.secondaryButton} onClick={handleDebugNode} disabled={debuggingNode || !selectedEditorNodeId}>
                {debuggingNode ? 'Debugging...' : 'Debug Selected Node'}
              </button>
            </div>
            {nodeDebugResult ? (
              <div className={styles.previewBlock}>
                <pre>{JSON.stringify(nodeDebugResult, null, 2)}</pre>
              </div>
            ) : (
              <div className={styles.empty}>Run a node debug session to inspect raw output.</div>
            )}
          </div>

          <div className={styles.panel}>
            <div className={styles.panelHeader}>
              <div>
                <div className={styles.panelEyebrow}>Validation</div>
                <div className={styles.panelTitle}>Workflow Checks</div>
              </div>
              <span className={styles.pill}>{validationResult?.ok ? 'Valid' : validationResult ? 'Needs fixes' : 'Not checked'}</span>
            </div>
            {validationResult ? (
              <div className={styles.timelineList}>
                {validationResult.issues.map((issue, index) => (
                  <div key={`${issue.path}-${index}`} className={styles.timelineItem}>
                    <strong>{issue.severity}</strong>
                    <span>{issue.path}</span>
                    <span>{issue.message}</span>
                    <span>validator</span>
                  </div>
                ))}
                {!validationResult.issues.length ? <div className={styles.empty}>No validation issues.</div> : null}
              </div>
            ) : (
              <div className={styles.empty}>Run validation to see workflow issues.</div>
            )}
            {bindingResolution ? (
              <div className={styles.previewBlock}>
                <pre>{JSON.stringify(bindingResolution.items, null, 2)}</pre>
              </div>
            ) : null}
          </div>
        </section>
      </main>

      <aside className={styles.inspector}>
        <div className={styles.inspectorCard}>
          <div className={styles.inspectorTitle}>SPEC Snapshot</div>
          {specSummary ? (
            <div className={styles.dataList}>
              <div className={styles.dataRow}><span>Workflow</span><strong>{specSummary.workflowName}</strong></div>
              <div className={styles.dataRow}><span>Schema</span><strong>{specSummary.schemaVersion}</strong></div>
              <div className={styles.dataRow}><span>Spec Hash</span><strong>{compactHash(specSummary.specHash)}</strong></div>
              <div className={styles.dataRow}><span>Subscriptions</span><strong>{specSummary.subscriptions.length}</strong></div>
              <div className={styles.dataRow}><span>Risk Rules</span><strong>{specSummary.mountedRisk.strategyRuleCount}</strong></div>
            </div>
          ) : (
            <div className={styles.empty}>{loading ? 'Loading SPEC summary...' : 'No SPEC summary available.'}</div>
          )}
        </div>

        <div className={styles.inspectorCard}>
          <div className={styles.inspectorTitle}>Release Package</div>
          {selectedReleasePackage ? (
            <div className={styles.dataList}>
              <div className={styles.dataRow}><span>Package</span><strong>{selectedReleasePackage.packageName}</strong></div>
              <div className={styles.dataRow}><span>Key</span><strong>{selectedReleasePackage.packageKey}</strong></div>
              <div className={styles.dataRow}><span>Latest</span><strong>{selectedReleasePackage.latestVersionLabel}</strong></div>
              <div className={styles.dataRow}><span>Releases</span><strong>{selectedReleasePackage.releaseCount}</strong></div>
              <div className={styles.dataRow}><span>Published</span><strong>{formatTime(selectedReleasePackage.publishedAt)}</strong></div>
            </div>
          ) : (
            <div className={styles.empty}>{loading ? 'Resolving release package...' : 'No package selected.'}</div>
          )}
        </div>

        <div className={styles.inspectorCard}>
          <div className={styles.inspectorTitle}>Latest Version</div>
          {latestReleaseVersion ? (
            <div className={styles.dataList}>
              <div className={styles.dataRow}><span>Version</span><strong>{latestReleaseVersion.versionLabel}</strong></div>
              <div className={styles.dataRow}><span>Hash</span><strong>{compactHash(latestReleaseVersion.specHash)}</strong></div>
              <div className={styles.dataRow}><span>Released</span><strong>{formatTime(latestReleaseVersion.publishedAt)}</strong></div>
              <div className={styles.dataRow}><span>Notes</span><strong>{latestReleaseVersion.releaseNotes || '—'}</strong></div>
            </div>
          ) : (
            <div className={styles.empty}>{loading ? 'Loading versions...' : 'No version selected.'}</div>
          )}
        </div>

        <div className={styles.inspectorCard}>
          <div className={styles.inspectorTitle}>Recent Deployments</div>
          <div className={styles.stackList}>
            {deployments.map((item) => (
              <button
                key={item.deploymentId}
                type="button"
                className={clsx(styles.stackCard, selectedPackageKey === item.packageKey && styles.stackCardActive)}
                onClick={() => setSelectedPackageKey(item.packageKey)}
              >
                <strong>{item.versionLabel}</strong>
                <span>{item.workflowName}</span>
                <span>{formatTime(item.deployedAt)}</span>
              </button>
            ))}
            {!deployments.length ? <div className={styles.empty}>{loading ? 'Loading deployments...' : 'No deployment record yet.'}</div> : null}
          </div>
        </div>
      </aside>
    </div>
  );
}

export default StudioWorkbenchPage;
