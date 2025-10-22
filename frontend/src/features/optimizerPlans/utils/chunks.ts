import type {
  OptimizerPlanDownloadReference,
  OptimizerPlanReport,
  OptimizerPlanReportChunkEntry
} from '../types';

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

export const toNumber = (value: unknown): number | null => {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) {
      return null;
    }
    const normalized = trimmed.endsWith('%') ? trimmed.slice(0, -1) : trimmed;
    const parsed = Number(normalized);
    return Number.isFinite(parsed) ? parsed : null;
  }
  if (typeof value === 'boolean') {
    return value ? 1 : 0;
  }
  return null;
};

const clampPercent = (value: number | null | undefined): number | null => {
  if (value === null || value === undefined) {
    return null;
  }
  if (!Number.isFinite(value)) {
    return null;
  }
  return Math.max(0, Math.min(100, value));
};

const resolvePercentFromProgress = (progress: Record<string, unknown> | null): number | null => {
  if (!progress) {
    return null;
  }
  const direct = toNumber(progress.percent ?? progress.progress);
  if (direct != null) {
    return direct <= 1 ? direct * 100 : direct;
  }
  const currentIndex = toNumber(progress.index);
  const totalCount = toNumber(progress.total ?? progress.chunks);
  if (currentIndex != null && totalCount) {
    return (currentIndex / totalCount) * 100;
  }
  return null;
};

const extractUpdatedAt = (
  progress: Record<string, unknown> | null,
  isActive: boolean,
  lastProgress: Record<string, unknown> | null
): string | null => {
  if (progress?.updatedAt && typeof progress.updatedAt === 'string') {
    return progress.updatedAt;
  }
  if (progress?.updated_at && typeof progress.updated_at === 'string') {
    return progress.updated_at;
  }
  if (!isActive || !lastProgress) {
    return null;
  }
  if (typeof lastProgress.updated_at === 'string') {
    return lastProgress.updated_at;
  }
  if (typeof lastProgress.updatedAt === 'string') {
    return lastProgress.updatedAt;
  }
  return null;
};

const resolveSamples = (
  progress: Record<string, unknown> | null,
  isActive: boolean,
  lastProgress: Record<string, unknown> | null,
  result: Record<string, unknown> | null
): number | null => {
  const samplesCandidate =
    progress?.samples ??
    (isActive && lastProgress ? toNumber(lastProgress.samples ?? lastProgress.evaluated) : null) ??
    result?.samples ??
    null;
  if (samplesCandidate == null) {
    return null;
  }
  const numeric = toNumber(samplesCandidate);
  return numeric != null ? numeric : null;
};

const collectTotalCount = (
  chunks: NonNullable<OptimizerPlanReport['chunks']>
): number => {
  const progressMap = chunks.progress ?? {};
  const resultsMap = chunks.results ?? {};
  const completedSet = new Set<number>(chunks.completedChunks ?? []);
  const countCandidates: number[] = [];
  if (typeof chunks.count === 'number' && Number.isFinite(chunks.count)) {
    countCandidates.push(Math.max(0, Math.trunc(chunks.count)));
  }
  for (const key of Object.keys(progressMap)) {
    const numeric = toNumber(key);
    if (numeric != null) {
      countCandidates.push(Math.max(0, Math.trunc(numeric)));
    }
  }
  for (const key of Object.keys(resultsMap)) {
    const numeric = toNumber(key);
    if (numeric != null) {
      countCandidates.push(Math.max(0, Math.trunc(numeric)));
    }
  }
  completedSet.forEach((value) => countCandidates.push(Math.max(0, Math.trunc(value))));
  return countCandidates.length ? Math.max(...countCandidates) : 0;
};

export const buildReportChunkEntries = (
  report: OptimizerPlanReport
): OptimizerPlanReportChunkEntry[] => {
  const { chunks, lastProgress, download: reportDownload } = report;
  if (!chunks) {
    return [];
  }
  const progressMap = chunks.progress ?? {};
  const resultsMap = chunks.results ?? {};
  const completedSet = new Set<number>(chunks.completedChunks ?? []);
  const total = collectTotalCount(chunks);
  if (total <= 0) {
    return [];
  }
  const activeChunk = lastProgress
    ? toNumber(lastProgress.chunk ?? lastProgress.current_chunk ?? lastProgress.active)
    : null;
  const entries: OptimizerPlanReportChunkEntry[] = [];

  for (let index = 1; index <= total; index += 1) {
    const key = String(index);
    const result = resultsMap[key] ?? null;
    const progress = progressMap[key] ?? null;
    const resultRecord = (result as unknown as Record<string, unknown>) ?? null;
    const progressRecord = (progress as unknown as Record<string, unknown>) ?? null;
    const chunkDownload = mergeDownloadReferences(
      result?.download ?? null,
      progress?.download ?? null,
      chunks.download ?? null,
      reportDownload ?? null
    );
    const normalizedDownload = chunkDownload
      ? {
          uri: chunkDownload.uri,
          id: chunkDownload.id,
          chunk: chunkDownload.chunk ?? index
        }
      : null;

    const isActive = activeChunk === index;
    const percentSource = progressRecord
      ? progressRecord['percent'] ?? progressRecord['progress']
      : null;
    let percent = clampPercent(toNumber(percentSource));
    if ((percent === null || percent === undefined) && isActive && lastProgress) {
      percent = clampPercent(resolvePercentFromProgress(lastProgress));
    }
    if ((percent === null || percent === undefined) && result) {
      percent = 100;
    }

    const updatedAt = extractUpdatedAt(progressRecord, isActive, lastProgress);
    const samples = resolveSamples(progressRecord, isActive, lastProgress, resultRecord);

    const status: OptimizerPlanReportChunkEntry['status'] = result || completedSet.has(index)
      ? 'completed'
      : progress || isActive
        ? 'running'
        : 'pending';

    entries.push({
      index,
      status,
      percent: clampPercent(percent ?? null),
      samples,
      updatedAt,
      completedAt: (result?.completedAt as string | null | undefined) ?? null,
      summary: (result?.summary as Record<string, unknown> | null | undefined) ?? {},
      download: normalizedDownload
    });
  }

  return entries;
};
