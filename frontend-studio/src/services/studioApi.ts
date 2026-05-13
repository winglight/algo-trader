import { resolveApiUrl } from './config';

export interface StudioWorkspaceSummary {
  workspaceId: string;
  name: string;
  strategyName: string;
  online: boolean;
  updatedAt?: string | null;
}

export interface StudioWorkspaceListResponse {
  items: StudioWorkspaceSummary[];
  selectedWorkspaceId?: string | null;
}

export interface StudioWorkspaceDetail {
  workspaceId: string;
  name: string;
  strategyName: string;
  notes?: string | null;
  selectedWorkflowId?: string | null;
  strategySpecHash?: string | null;
  strategySpecUpdatedAt?: string | null;
}

export interface StudioWorkspaceResponse {
  workspace: StudioWorkspaceDetail;
  updatedAt?: string | null;
}

export interface StudioSpecDeploymentRecord {
  deploymentId: string;
  packageKey: string;
  versionLabel: string;
  workflowId: string;
  workflowName: string;
  schemaVersion: string;
  specHash: string;
  deployedAt: string;
  changeNote?: string | null;
}

export interface StudioSpecDeploymentListResponse {
  items: StudioSpecDeploymentRecord[];
}

export interface StudioReleasePackageSummary {
  packageKey: string;
  packageName: string;
  workspaceId: string;
  workspaceName: string;
  workflowId: string;
  workflowName: string;
  latestVersionLabel: string;
  latestSpecHash: string;
  publishedAt: string;
  releaseCount: number;
}

export interface StudioReleasePackageListResponse {
  items: StudioReleasePackageSummary[];
}

async function fetchJson<T>(path: string): Promise<T> {
  const response = await fetch(resolveApiUrl(path), {
    headers: {
      Accept: 'application/json'
    }
  });
  if (!response.ok) {
    throw new Error(`Request failed: ${response.status}`);
  }
  return (await response.json()) as T;
}

export function fetchWorkspaces() {
  return fetchJson<StudioWorkspaceListResponse>('/strategy-studio/workspaces');
}

export function fetchActiveWorkspace() {
  return fetchJson<StudioWorkspaceResponse>('/strategy-studio/workspace');
}

export function fetchSpecDeployments() {
  return fetchJson<StudioSpecDeploymentListResponse>('/strategy-studio/spec/deployments');
}

export function fetchReleasePackages() {
  return fetchJson<StudioReleasePackageListResponse>('/studio/releases/packages');
}
