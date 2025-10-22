import type { OptimizerJobItem } from '@features/optimizer/types';
import type {
  OptimizerPlanDetailReportView,
  OptimizerPlanDownloadReference,
  OptimizerPlanReport
} from './types';
import { buildReportChunkEntries } from './utils/chunks';

const normalizeKey = (value: unknown): string | null => {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return String(value);
  }
  return null;
};

const registerJobKey = (
  map: Map<string, OptimizerJobItem>,
  value: unknown,
  job: OptimizerJobItem
) => {
  const key = normalizeKey(value);
  if (key) {
    map.set(key, job);
  }
};

const registerTaskKey = (
  map: Map<string, OptimizerJobItem>,
  value: unknown,
  job: OptimizerJobItem
) => {
  const key = normalizeKey(value);
  if (key && !map.has(key)) {
    map.set(key, job);
  }
};

const registerTaskFromRecord = (
  map: Map<string, OptimizerJobItem>,
  record: Record<string, unknown> | null | undefined,
  job: OptimizerJobItem,
  depth = 0
) => {
  if (!record || typeof record !== 'object' || depth > 2) {
    return;
  }
  registerTaskKey(map, record['task_id'], job);
  registerTaskKey(map, record['taskId'], job);
  registerTaskKey(map, record['task-id'], job);
  registerTaskKey(map, record['task'], job);
  registerTaskKey(map, record['id'], job);
  for (const [key, value] of Object.entries(record)) {
    if (value === null || value === undefined) {
      continue;
    }
    if (typeof value === 'string' || typeof value === 'number') {
      if (key.toLowerCase().includes('task')) {
        registerTaskKey(map, value, job);
      }
    } else if (typeof value === 'object' && !Array.isArray(value)) {
      registerTaskFromRecord(map, value as Record<string, unknown>, job, depth + 1);
    }
  }
};

export const buildOptimizerPlanReportViews = (
  reports: OptimizerPlanReport[],
  jobs: OptimizerJobItem[]
): OptimizerPlanDetailReportView[] => {
  if (reports.length === 0) {
    return [];
  }

  const jobById = new Map<string, OptimizerJobItem>();
  const jobByTaskId = new Map<string, OptimizerJobItem>();

  jobs.forEach((job) => {
    registerJobKey(jobById, job.id, job);
    registerJobKey(jobById, job.legacyJobId, job);
    const metadata = job.metadata ?? {};
    registerJobKey(jobById, metadata['job_id'], job);
    registerJobKey(jobById, metadata['jobId'], job);
    registerJobKey(jobById, metadata['legacy_job_id'], job);
    registerJobKey(jobById, metadata['legacyJobId'], job);
    registerTaskFromRecord(jobByTaskId, metadata as Record<string, unknown>, job);
    const summary = job.result?.summary;
    if (summary && typeof summary === 'object') {
      registerTaskFromRecord(jobByTaskId, summary as Record<string, unknown>, job);
    }
  });

  return reports.map((report) => {
    const chunkEntries = buildReportChunkEntries(report);
    const firstChunkDownload = chunkEntries.find((entry) => entry.download)?.download ?? null;

    const job =
      (report.jobId ? jobById.get(report.jobId) ?? null : null) ??
      jobById.get(report.taskId) ??
      jobByTaskId.get(report.taskId) ??
      null;

    const summarySource: Record<string, unknown> = {};
    if (report.summary && typeof report.summary === 'object') {
      Object.assign(summarySource, report.summary);
    }
    const jobSummary = job?.result?.summary;
    if (jobSummary && typeof jobSummary === 'object') {
      Object.assign(summarySource, jobSummary);
    }
    const mergedSummary = Object.keys(summarySource).length > 0 ? summarySource : null;

    const effectiveDownload = mergeDownloadReferences(
      toDownloadReference(job?.result?.combinationsUri ?? null),
      report.download ?? null,
      report.chunks?.download ?? null,
      firstChunkDownload
    );

    const view: OptimizerPlanDetailReportView = {
      report,
      jobSummary: mergedSummary,
      effectiveDownload,
      chunks: chunkEntries
    };

    return view;
  });
};
const mergeDownloadReferences = (
  ...references: Array<OptimizerPlanDownloadReference | null | undefined>
): OptimizerPlanDownloadReference | null => {
  let uri: string | null = null;
  let id: string | null = null;
  let chunk: number | null = null;
  for (const reference of references) {
    if (!reference) {
      continue;
    }
    if (!uri && reference.uri) {
      uri = reference.uri;
    }
    if (!id && reference.id) {
      id = reference.id;
    }
    if (chunk === null && reference.chunk !== undefined) {
      chunk = reference.chunk ?? null;
    }
  }
  if (!uri && !id) {
    return null;
  }
  return { uri, id, chunk };
};

const toDownloadReference = (uri: string | null | undefined): OptimizerPlanDownloadReference | null => {
  if (typeof uri !== 'string') {
    return null;
  }
  const trimmed = uri.trim();
  if (!trimmed) {
    return null;
  }
  return { uri: trimmed, id: null, chunk: null };
};

