import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  applyResearchSourceAction,
  crawlResearchSource,
  createResearchCollectRun,
  deleteResearchSource,
  createResearchSourcesFromInput,
  evaluateResearchSource,
  fetchResearchCollectRuns,
  fetchResearchSettings,
  fetchResearchSource,
  fetchResearchSources,
  generateResearchSubtitles,
  generateResearchPreset,
  saveResearchSettings,
  type StudioResearchCollectRun,
  type StudioResearchSettings,
  type StudioResearchSource
} from '@services/studioApi';
import { subscribeWebSocket } from '@services/websocketHub';
import { useAppDispatch } from '@store/hooks';
import { setActiveView } from '@store/studioShellSlice';
import { addToast } from '@store/toastSlice';
import { useTopModalDismiss } from '../utils/modalDismiss';
import styles from './StudioResearchInboxPage.module.css';

const defaultSettings: StudioResearchSettings = {
  collectEnabled: false,
  allowedSources: ['manual', 'github', 'youtube', 'reddit', 'tradingview'],
  manualEntryAutoEvaluate: true,
  collectCron: '0 8 * * *',
  maxSourcesPerRun: 100,
  sourceUrls: {
    github: ['https://github.com/search?q=trading+strategy+language%3APython&type=repositories&s=updated&o=desc'],
    youtube: ['https://www.youtube.com/results?search_query=trading+strategy+indicator'],
    reddit: ['https://www.reddit.com/r/algotrading/.rss'],
    tradingview: ['https://www.tradingview.com/scripts/?script_type=indicators']
  },
  dedup: { enabled: true, titleSimilarityThreshold: 0.86, contentHashEnabled: true },
  llm: {
    enabled: true,
    summaryTemplateId: 'strategy-research-summary-default',
    evaluationTemplateId: 'strategy-research-evaluation-default'
  },
  thresholds: { rejectBelow: 40, watchBelow: 60, reviewBelow: 75 },
  researchDailyReportEnabled: true
};

const scoreValue = (evaluation: Record<string, unknown> | null | undefined, key: string): string => {
  const value = evaluation?.[key];
  return typeof value === 'number' ? value.toFixed(0) : 'n/a';
};

const jsonText = (value: unknown): string => JSON.stringify(value ?? {}, null, 2);
const researchSourceOptions = ['github', 'youtube', 'reddit', 'tradingview'];
const researchPageSize = 10;
const statusLabels: Record<string, string> = {
  review: 'RV',
  user_review: 'RV',
  reject: 'RJ',
  user_reject: 'RJ'
};
const formatDateTime = (value: string | null | undefined): string => {
  if (!value) {
    return 'n/a';
  }
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString();
};
const youtubeEmbedUrl = (url: string | null | undefined): string | null => {
  if (!url) {
    return null;
  }
  try {
    const parsed = new URL(url);
    const videoId = parsed.hostname.endsWith('youtu.be')
      ? parsed.pathname.replace('/', '')
      : parsed.searchParams.get('v');
    return videoId ? `https://www.youtube.com/embed/${videoId}` : null;
  } catch {
    return null;
  }
};
const isHttpUrl = (value: string): boolean => {
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
};
const scoreNumber = (evaluation: Record<string, unknown> | null | undefined, key: string): string | null => {
  const value = evaluation?.[key];
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(0) : null;
};
const statusBadgeText = (status: string): string => {
  const normalized = status.trim().toLowerCase();
  if (statusLabels[normalized]) {
    return statusLabels[normalized];
  }
  const withoutUser = normalized.startsWith('user_') ? normalized.slice(5) : normalized;
  if (statusLabels[withoutUser]) {
    return statusLabels[withoutUser];
  }
  return withoutUser
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part[0]?.toUpperCase() ?? '')
    .join('');
};
const decodeHtmlEntities = (value: string): string =>
  value
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
const trimUrlPunctuation = (value: string): { url: string; trailing: string } => {
  let url = value;
  let trailing = '';
  while (/[),.;:!?]$/.test(url)) {
    if (url.endsWith(')') && url.includes('(')) {
      break;
    }
    trailing = `${url.slice(-1)}${trailing}`;
    url = url.slice(0, -1);
  }
  return { url, trailing };
};
type MediaKind = 'image' | 'video' | 'audio';
type MediaDescriptor = {
  kind: MediaKind;
  url: string;
  label: string;
};
const imageFormats = new Set(['avif', 'gif', 'jpeg', 'jpg', 'png', 'svg', 'webp']);
const videoFormats = new Set(['m4v', 'mov', 'mp4', 'ogg', 'ogv', 'webm']);
const audioFormats = new Set(['aac', 'flac', 'm4a', 'mp3', 'oga', 'wav']);
const mediaDescriptor = (rawUrl: string, label?: string): MediaDescriptor | null => {
  const decoded = decodeHtmlEntities(rawUrl.trim());
  if (!isHttpUrl(decoded)) {
    return null;
  }
  try {
    const parsed = new URL(decoded);
    const pathnameExtension = parsed.pathname.split('.').pop()?.toLowerCase() ?? '';
    const formatParam = (parsed.searchParams.get('format') ?? '').toLowerCase();
    const extension = formatParam || pathnameExtension;
    const descriptorLabel = label?.trim() || decoded;
    if (imageFormats.has(extension)) {
      return { kind: 'image', url: decoded, label: descriptorLabel };
    }
    if (videoFormats.has(extension)) {
      return { kind: 'video', url: decoded, label: descriptorLabel };
    }
    if (audioFormats.has(extension)) {
      return { kind: 'audio', url: decoded, label: descriptorLabel };
    }
  } catch {
    return null;
  }
  return null;
};
const runKindLabel = (run: StudioResearchCollectRun): string =>
  run.runId.startsWith('crawl_') || run.sourcesRequested.includes('crawl') ? 'Crawl' : 'Collect';
const runProgressText = (run: StudioResearchCollectRun): string => {
  if (runKindLabel(run) === 'Crawl') {
    const running = run.items.filter((item) => item.status === 'running').length;
    const queued = run.items.filter((item) => item.status === 'queued').length;
    const completed = run.items.filter((item) => item.status === 'completed').length;
    const failed = run.items.filter((item) => item.status === 'failed').length;
    return `${completed} completed · ${running} running · ${queued} queued · ${failed} failed`;
  }
  return `${run.totalCreated} created · ${run.totalDuplicates} dup · ${run.totalFailed} failed`;
};
const sourceString = (source: Record<string, unknown>, key: string): string | null => {
  const value = source[key];
  return typeof value === 'string' && value.trim() ? value.trim() : null;
};
const isRecord = (value: unknown): value is Record<string, unknown> =>
  Boolean(value && typeof value === 'object' && !Array.isArray(value));
const isResearchCollectRun = (value: unknown): value is StudioResearchCollectRun =>
  isRecord(value) && typeof value.runId === 'string' && typeof value.status === 'string' && Array.isArray(value.items);
const isResearchSource = (value: unknown): value is StudioResearchSource =>
  isRecord(value) && typeof value.sourceId === 'string' && typeof value.sourceType === 'string' && typeof value.title === 'string';
const isResearchEventEnvelope = (envelope: Record<string, unknown>, topic: string): boolean => {
  const eventName = envelope.event ?? envelope.topic ?? envelope.channel;
  return eventName === topic;
};
const researchEventPayload = (envelope: Record<string, unknown>): Record<string, unknown> => {
  if (isRecord(envelope.payload)) {
    return envelope.payload;
  }
  return envelope;
};
const mergeCollectRun = (items: StudioResearchCollectRun[], run: StudioResearchCollectRun): StudioResearchCollectRun[] => {
  const existingIndex = items.findIndex((item) => item.runId === run.runId);
  if (existingIndex < 0) {
    return [run, ...items].slice(0, 5);
  }
  const next = [...items];
  next[existingIndex] = run;
  return next;
};
const mergeSource = (items: StudioResearchSource[], source: StudioResearchSource): StudioResearchSource[] => {
  const existingIndex = items.findIndex((item) => item.sourceId === source.sourceId);
  if (existingIndex < 0) {
    return items;
  }
  const next = [...items];
  next[existingIndex] = source;
  return next;
};
const markdownBlocks = (markdown: string): Array<{ kind: 'heading' | 'list' | 'paragraph' | 'code'; text: string; level?: number; items?: string[] }> => {
  const blocks: Array<{ kind: 'heading' | 'list' | 'paragraph' | 'code'; text: string; level?: number; items?: string[] }> = [];
  const lines = markdown.replace(/\r\n/g, '\n').split('\n');
  let paragraph: string[] = [];
  let list: string[] = [];
  let code: string[] | null = null;
  const flushParagraph = () => {
    if (paragraph.length) {
      blocks.push({ kind: 'paragraph', text: paragraph.join(' ') });
      paragraph = [];
    }
  };
  const flushList = () => {
    if (list.length) {
      blocks.push({ kind: 'list', text: '', items: list });
      list = [];
    }
  };
  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    if (line.startsWith('```')) {
      flushParagraph();
      flushList();
      if (code) {
        blocks.push({ kind: 'code', text: code.join('\n') });
        code = null;
      } else {
        code = [];
      }
      continue;
    }
    if (code) {
      code.push(rawLine);
      continue;
    }
    if (!line.trim()) {
      flushParagraph();
      flushList();
      continue;
    }
    const heading = /^(#{1,4})\s+(.+)$/.exec(line);
    if (heading) {
      flushParagraph();
      flushList();
      blocks.push({ kind: 'heading', level: heading[1].length, text: heading[2].trim() });
      continue;
    }
    const listItem = /^[-*]\s+(.+)$/.exec(line.trim());
    if (listItem) {
      flushParagraph();
      list.push(listItem[1].trim());
      continue;
    }
    flushList();
    paragraph.push(line.trim());
  }
  flushParagraph();
  flushList();
  if (code) {
    blocks.push({ kind: 'code', text: code.join('\n') });
  }
  return blocks.slice(0, 80);
};

function StudioResearchInboxPage() {
  const dispatch = useAppDispatch();
  const [sources, setSources] = useState<StudioResearchSource[]>([]);
  const [sourcesPage, setSourcesPage] = useState(1);
  const [sourcesTotal, setSourcesTotal] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [settings, setSettings] = useState<StudioResearchSettings>(defaultSettings);
  const [mode, setMode] = useState<'inbox' | 'settings'>('inbox');
  const [feedback, setFeedback] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [settingsSaving, setSettingsSaving] = useState(false);
  const [generatingSubtitlesId, setGeneratingSubtitlesId] = useState<string | null>(null);
  const [crawlingSourceId, setCrawlingSourceId] = useState<string | null>(null);
  const [manualModalOpen, setManualModalOpen] = useState(false);
  const [noteModalOpen, setNoteModalOpen] = useState(false);
  const [duplicateModalOpen, setDuplicateModalOpen] = useState(false);
  const [presetModalOpen, setPresetModalOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<StudioResearchSource | null>(null);
  const [deletingSourceId, setDeletingSourceId] = useState<string | null>(null);
  const [collectModalOpen, setCollectModalOpen] = useState(false);
  const [collecting, setCollecting] = useState(false);
  const [collectRuns, setCollectRuns] = useState<StudioResearchCollectRun[]>([]);
  const [activeCollectRun, setActiveCollectRun] = useState<StudioResearchCollectRun | null>(null);
  const [sidebarTab, setSidebarTab] = useState<'ideas' | 'runs'>('ideas');
  const activeCollectRunIdRef = useRef<string | null>(null);
  const manualModalDismiss = useTopModalDismiss(manualModalOpen, () => setManualModalOpen(false));
  const noteModalDismiss = useTopModalDismiss(noteModalOpen, () => setNoteModalOpen(false));
  const duplicateModalDismiss = useTopModalDismiss(duplicateModalOpen, () => setDuplicateModalOpen(false));
  const presetModalDismiss = useTopModalDismiss(presetModalOpen, () => setPresetModalOpen(false));
  const deleteConfirmModalDismiss = useTopModalDismiss(Boolean(deleteTarget), () => setDeleteTarget(null));
  const collectModalDismiss = useTopModalDismiss(collectModalOpen, () => setCollectModalOpen(false));
  const [manualInput, setManualInput] = useState('');
  const [filters, setFilters] = useState({
    status: '',
    sourceType: '',
    query: ''
  });
  const [searchText, setSearchText] = useState('');
  const [noteText, setNoteText] = useState('');
  const [duplicateOfSourceId, setDuplicateOfSourceId] = useState('');
  const [presetDraft, setPresetDraft] = useState({ presetId: '', name: '' });
  const listScrollRef = useRef<HTMLDivElement | null>(null);

  const selectCollectRun = useCallback((run: StudioResearchCollectRun | null) => {
    activeCollectRunIdRef.current = run?.runId ?? null;
    setActiveCollectRun(run);
  }, []);

  const selected = useMemo(
    () => sources.find((item) => item.sourceId === selectedId) ?? sources[0] ?? null,
    [selectedId, sources]
  );
  const selectedMediaUrls = useMemo(() => {
    const raw = selected?.source?.mediaUrls;
    return Array.isArray(raw) ? raw.map((item) => String(item)).filter(Boolean) : [];
  }, [selected]);
  const selectedYoutubeEmbedUrl = useMemo(
    () => selected?.sourceType === 'youtube' ? youtubeEmbedUrl(selected.url) : null,
    [selected]
  );
  const selectedReadmeMarkdown = useMemo(() => {
    const raw = selected?.source?.githubReadmeMarkdown;
    return typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedReadmeBlocks = useMemo(
    () => selectedReadmeMarkdown ? markdownBlocks(selectedReadmeMarkdown) : [],
    [selectedReadmeMarkdown]
  );
  const selectedDescriptionMarkdown = useMemo(() => {
    const raw = selected?.source?.description;
    const isMarkdown = selected?.source?.markdown === true || selected?.source?.contentFormat === 'markdown';
    return isMarkdown && typeof raw === 'string' ? raw.trim() : '';
  }, [selected]);
  const selectedDescriptionBlocks = useMemo(
    () => selectedDescriptionMarkdown ? markdownBlocks(selectedDescriptionMarkdown) : [],
    [selectedDescriptionMarkdown]
  );
  const manualInputIsUrlBatch = useMemo(() => {
    const lines = manualInput.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    return lines.length > 0 && lines.every(isHttpUrl);
  }, [manualInput]);

  const loadSources = useCallback(async (page: number, append = false) => {
    if (append) {
      setLoadingMore(true);
    } else {
      setLoading(true);
    }
    setError(null);
    try {
      const sourcePayload = await fetchResearchSources({
        status: filters.status || undefined,
        sourceType: filters.sourceType || undefined,
        query: filters.query || undefined,
        page,
        pageSize: researchPageSize
      });
      setSources((current) => append ? [...current, ...sourcePayload.items] : sourcePayload.items);
      setSourcesPage(sourcePayload.page);
      setSourcesTotal(sourcePayload.total);
      setSelectedId((current) => {
        if (append) {
          return current;
        }
        return current && sourcePayload.items.some((item) => item.sourceId === current)
          ? current
          : sourcePayload.items[0]?.sourceId ?? null;
      });
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to load research ideas.');
    } finally {
      if (append) {
        setLoadingMore(false);
      } else {
        setLoading(false);
      }
    }
  }, [filters.query, filters.sourceType, filters.status]);

  const applySearch = () => {
    setFilters((current) => ({ ...current, query: searchText.trim() }));
  };

  const refresh = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [settingsPayload, collectRunsPayload] = await Promise.all([
        fetchResearchSettings(),
        fetchResearchCollectRuns({ pageSize: 5 })
      ]);
      setSettings(settingsPayload.settings);
      setCollectRuns(collectRunsPayload.items);
      setActiveCollectRun((current) => {
        if (!current) {
          return current;
        }
        const next = collectRunsPayload.items.find((run) => run.runId === current.runId) ?? current;
        activeCollectRunIdRef.current = next.runId;
        return next;
      });
      await loadSources(1, false);
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to load research inbox.');
    } finally {
      setLoading(false);
    }
  }, [loadSources]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const topic = 'strategy_studio.research';
    let subscribed = false;
    const sendSubscribe = (handle: ReturnType<typeof subscribeWebSocket>) => {
      if (!subscribed && handle.send({ action: 'subscribe', topics: [topic] })) {
        subscribed = true;
      }
    };
    const subscription = subscribeWebSocket({
      name: 'strategy-studio-research-events',
      path: '/ws/events',
      onOpen: () => {
        subscribed = false;
        sendSubscribe(subscription);
      },
      onMessage: (raw) => {
        let parsed: unknown;
        try {
          parsed = JSON.parse(raw);
        } catch {
          return;
        }
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          return;
        }
        const envelope = parsed as Record<string, unknown>;
        if (envelope.type === 'event' && isResearchEventEnvelope(envelope, topic)) {
          const payload = researchEventPayload(envelope);
          const run = payload.run;
          const source = payload.source;
          if (isResearchCollectRun(run)) {
            setCollectRuns((current) => mergeCollectRun(current, run));
            setActiveCollectRun((current) => {
              if (current?.runId === run.runId || activeCollectRunIdRef.current === run.runId) {
                activeCollectRunIdRef.current = run.runId;
                return run;
              }
              return current;
            });
          }
          if (isResearchSource(source)) {
            setSources((current) => mergeSource(current, source));
          }
        } else if (envelope.type === 'error') {
          const message = typeof envelope.message === 'string' ? envelope.message : '';
          if (message.includes(topic)) {
            setError(`Research realtime update failed: ${message}`);
          }
        }
      },
      onClose: () => {
        subscribed = false;
      }
    });
    sendSubscribe(subscription);
    return () => {
      if (subscribed) {
        subscription.send({ action: 'unsubscribe', topics: [topic] });
      }
      subscription.dispose();
    };
  }, []);

  useEffect(() => {
    if (!selected || selected.sourceType !== 'github' || selectedReadmeMarkdown) {
      return;
    }
    let cancelled = false;
    const loadSourceDetail = async () => {
      try {
        const result = await fetchResearchSource(selected.sourceId);
        if (cancelled) {
          return;
        }
        setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      } catch (nextError) {
        if (!cancelled) {
          setError(nextError instanceof Error ? nextError.message : 'Failed to load GitHub README.');
        }
      }
    };
    void loadSourceDetail();
    return () => {
      cancelled = true;
    };
  }, [selected, selectedReadmeMarkdown]);

  useEffect(() => {
    if (!feedback) {
      return;
    }
    dispatch(addToast({ message: feedback, variant: 'success', duration: 3000 }));
  }, [dispatch, feedback]);

  useEffect(() => {
    if (!error) {
      return;
    }
    dispatch(addToast({ message: error, variant: 'error', duration: 3000 }));
  }, [dispatch, error]);

  const submitManualIdea = async () => {
    if (!manualInput.trim()) {
      setError('Idea content or URLs are required.');
      return;
    }
    setError(null);
    setFeedback(null);
    try {
      const response = await createResearchSourcesFromInput({ content: manualInput });
      setManualInput('');
      setManualModalOpen(false);
      setFeedback(
        manualInputIsUrlBatch
          ? `${response.sources.length} crawl ${response.sources.length === 1 ? 'job' : 'jobs'} queued.`
          : 'Idea saved.'
      );
      await refresh();
      setSelectedId(response.sources[0]?.sourceId ?? null);
      const runId = response.sources.map((source) => sourceString(source.source, 'crawlRunId')).find(Boolean);
      if (manualInputIsUrlBatch && runId) {
        const runs = await fetchResearchCollectRuns({ pageSize: 5 });
        setCollectRuns(runs.items);
        selectCollectRun(runs.items.find((run) => run.runId === runId) ?? null);
        setSidebarTab('runs');
        setCollectModalOpen(true);
      }
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save idea.');
    }
  };

  const runCollect = async () => {
    setError(null);
    setFeedback(null);
    setCollectModalOpen(true);
    setCollecting(true);
    selectCollectRun({
      runId: 'starting',
      status: 'running',
      sourcesRequested: settings.allowedSources.filter((source) => source !== 'manual'),
      totalFound: 0,
      totalCreated: 0,
      totalDuplicates: 0,
      totalFailed: 0,
      items: [],
      logs: ['starting collect run...']
    });
    try {
      const result = await createResearchCollectRun({
        sourceTypes: settings.allowedSources.filter((source) => source !== 'manual'),
        maxSources: settings.maxSourcesPerRun,
        sourceUrls: settings.sourceUrls
      });
      selectCollectRun(result.run);
      setFeedback(`Collect run ${result.run.status}.`);
      await refresh();
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to run research collection.');
      setActiveCollectRun((current) => current ? {
        ...current,
        status: 'failed',
        logs: [...current.logs, nextError instanceof Error ? nextError.message : 'Failed to run research collection.']
      } : current);
    } finally {
      setCollecting(false);
    }
  };

  const runEvaluation = async (sourceId: string) => {
    setError(null);
    setFeedback(null);
    const result = await evaluateResearchSource(sourceId);
    if (!result.ok) {
      setError(result.error || 'Evaluation failed.');
      await refresh();
      return;
    }
    setFeedback('Evaluation completed.');
    await refresh();
  };

  const applyAction = async (sourceId: string, actionType: 'reject' | 'watch' | 'unwatch' | 'review') => {
    setError(null);
    await applyResearchSourceAction(sourceId, { actionType });
    setFeedback(`Marked ${actionType}.`);
    await refresh();
  };

  const confirmDeleteSource = async () => {
    if (!deleteTarget) {
      return;
    }
    const targetId = deleteTarget.sourceId;
    setError(null);
    setDeletingSourceId(targetId);
    try {
      await deleteResearchSource(targetId);
      setDeleteTarget(null);
      setFeedback('Idea deleted.');
      await refresh();
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to delete idea.');
    } finally {
      setDeletingSourceId(null);
    }
  };

  const handleListScroll = () => {
    const element = listScrollRef.current;
    if (!element || loading || loadingMore || sources.length >= sourcesTotal) {
      return;
    }
    const remaining = element.scrollHeight - element.scrollTop - element.clientHeight;
    if (remaining < 80) {
      void loadSources(sourcesPage + 1, true);
    }
  };

  const addNote = async (sourceId: string) => {
    if (!noteText.trim()) {
      setError('Note is required.');
      return;
    }
    setError(null);
    await applyResearchSourceAction(sourceId, { actionType: 'add_note', note: noteText.trim() });
    setNoteText('');
    setNoteModalOpen(false);
    setFeedback('Note saved.');
    await refresh();
  };

  const markDuplicate = async (sourceId: string) => {
    if (!duplicateOfSourceId.trim()) {
      setError('Duplicate source id is required.');
      return;
    }
    setError(null);
    await applyResearchSourceAction(sourceId, {
      actionType: 'mark_duplicate',
      duplicateOfSourceId: duplicateOfSourceId.trim()
    });
    setDuplicateOfSourceId('');
    setDuplicateModalOpen(false);
    setFeedback('Duplicate link saved.');
    await refresh();
  };

  const generatePreset = async (source: StudioResearchSource) => {
    setError(null);
    setFeedback(null);
    try {
      const result = await generateResearchPreset(source.sourceId, {
        presetId: presetDraft.presetId || null,
        name: presetDraft.name || source.title,
        category: 'research',
        conflictPolicy: 'version'
      });
      setPresetDraft({ presetId: '', name: '' });
      setPresetModalOpen(false);
      setFeedback(`Preset generated: ${result.preset.presetId}`);
      await refresh();
      dispatch(setActiveView('workspace'));
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to generate preset.');
    }
  };

  const generateSubtitles = async (source: StudioResearchSource) => {
    setError(null);
    setFeedback(null);
    setGeneratingSubtitlesId(source.sourceId);
    try {
      const result = await generateResearchSubtitles(source.sourceId);
      if (!result.ok) {
        setError(result.error || 'Failed to generate subtitles.');
        return;
      }
      setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      setSelectedId(result.source.sourceId);
      setFeedback(`Subtitles saved${result.subtitleLanguage ? ` (${result.subtitleLanguage})` : ''}.`);
      await refresh();
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to generate subtitles.');
    } finally {
      setGeneratingSubtitlesId(null);
    }
  };

  const crawlSource = async (source: StudioResearchSource) => {
    setError(null);
    setFeedback(null);
    setCrawlingSourceId(source.sourceId);
    try {
      const result = await crawlResearchSource(source.sourceId);
      setSources((current) => current.map((item) => item.sourceId === result.source.sourceId ? result.source : item));
      setSelectedId(result.source.sourceId);
      setFeedback('Crawl queued.');
      await refresh();
      const runId = sourceString(result.source.source, 'crawlRunId');
      if (runId) {
        activeCollectRunIdRef.current = runId;
        const runs = await fetchResearchCollectRuns({ pageSize: 5 });
        setCollectRuns(runs.items);
        selectCollectRun(runs.items.find((run) => run.runId === runId) ?? null);
        setSidebarTab('runs');
        setCollectModalOpen(true);
      }
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to queue crawl.');
    } finally {
      setCrawlingSourceId(null);
    }
  };

  const saveSettings = async () => {
    setError(null);
    setFeedback(null);
    setSettingsSaving(true);
    try {
      const result = await saveResearchSettings(settings);
      const refreshed = await fetchResearchSettings();
      setSettings(refreshed.settings ?? result.settings);
      setFeedback('Settings saved.');
    } catch (nextError) {
      setError(nextError instanceof Error ? nextError.message : 'Failed to save settings.');
    } finally {
      setSettingsSaving(false);
    }
  };

  const sourceUrlsText = (sourceType: string): string => (settings.sourceUrls?.[sourceType] ?? []).join('\n');

  const updateSourceUrls = (sourceType: string, value: string) => {
    setSettings((current) => ({
      ...current,
      sourceUrls: {
        ...(current.sourceUrls ?? {}),
        [sourceType]: value
          .split('\n')
          .map((item) => item.trim())
          .filter(Boolean)
      }
    }));
  };

  const toggleAllowedSource = (sourceType: string, enabled: boolean) => {
    setSettings((current) => ({
      ...current,
      allowedSources: enabled
        ? Array.from(new Set([...current.allowedSources, sourceType]))
        : current.allowedSources.filter((item) => item !== sourceType)
    }));
  };

  return (
    <section className={styles.shell}>
      <div className={styles.header}>
        <div>
          <h2>Research Inbox</h2>
          <p>Manual Strategy Ideas and AI triage for the Strategy Studio flow.</p>
        </div>
        <div className={styles.segmented}>
          <button type="button" className={mode === 'inbox' ? styles.active : ''} onClick={() => setMode('inbox')}>Inbox</button>
          <button type="button" className={mode === 'settings' ? styles.active : ''} onClick={() => setMode('settings')}>Settings</button>
        </div>
      </div>
      {mode === 'settings' ? (
        <div className={styles.settingsPanel}>
          <div className={styles.settingsSection}>
            <h3>Automation</h3>
            <div className={styles.settingsGrid}>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.collectEnabled} onChange={(event) => setSettings({ ...settings, collectEnabled: event.target.checked })} />
                <span>Collect enabled</span>
              </label>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.manualEntryAutoEvaluate} onChange={(event) => setSettings({ ...settings, manualEntryAutoEvaluate: event.target.checked })} />
                <span>Auto-evaluate manual ideas</span>
              </label>
              <label className={styles.checkField}>
                <input type="checkbox" checked={settings.llm.enabled} onChange={(event) => setSettings({ ...settings, llm: { ...settings.llm, enabled: event.target.checked } })} />
                <span>LLM enabled</span>
              </label>
              <label>
                <span>Collect cron</span>
                <input value={settings.collectCron} onChange={(event) => setSettings({ ...settings, collectCron: event.target.value })} />
              </label>
              <label>
                <span>Max per run</span>
                <input type="number" value={settings.maxSourcesPerRun} onChange={(event) => setSettings({ ...settings, maxSourcesPerRun: Number(event.target.value) || 1 })} />
              </label>
              <label>
                <span>Reject below</span>
                <input type="number" value={settings.thresholds.rejectBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, rejectBelow: Number(event.target.value) } })} />
              </label>
              <label>
                <span>Watch below</span>
                <input type="number" value={settings.thresholds.watchBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, watchBelow: Number(event.target.value) } })} />
              </label>
              <label>
                <span>Review below</span>
                <input type="number" value={settings.thresholds.reviewBelow} onChange={(event) => setSettings({ ...settings, thresholds: { ...settings.thresholds, reviewBelow: Number(event.target.value) } })} />
              </label>
            </div>
          </div>
          <div className={styles.settingsSection}>
            <h3>Sources</h3>
            <div className={styles.sourceGrid}>
              {researchSourceOptions.map((sourceType) => (
                <label key={sourceType} className={styles.sourceField}>
                  <span className={styles.sourceFieldHeader}>
                    <span>{sourceType}</span>
                    <input
                      type="checkbox"
                      checked={settings.allowedSources.includes(sourceType)}
                      onChange={(event) => toggleAllowedSource(sourceType, event.target.checked)}
                    />
                  </span>
                  <textarea
                    value={sourceUrlsText(sourceType)}
                    onChange={(event) => updateSourceUrls(sourceType, event.target.value)}
                    placeholder="One URL per line"
                  />
                </label>
              ))}
            </div>
          </div>
          <div className={styles.settingsActions}>
            <button type="button" className={styles.primary} onClick={saveSettings} disabled={settingsSaving}>
              {settingsSaving ? 'Saving...' : 'Save settings'}
            </button>
          </div>
        </div>
      ) : (
        <div className={styles.layout}>
          <div className={styles.list}>
            <div className={styles.sideTabs}>
              <button
                type="button"
                className={sidebarTab === 'ideas' ? styles.sideTabActive : undefined}
                onClick={() => setSidebarTab('ideas')}
              >
                Ideas {loading ? '...' : `(${sources.length}/${sourcesTotal})`}
              </button>
              <button
                type="button"
                className={sidebarTab === 'runs' ? styles.sideTabActive : undefined}
                onClick={() => setSidebarTab('runs')}
              >
                Runs
              </button>
            </div>
            {sidebarTab === 'ideas' ? (
              <>
                <div className={styles.filters}>
                  <form
                    className={styles.searchRow}
                    onSubmit={(event) => {
                      event.preventDefault();
                      applySearch();
                    }}
                  >
                    <input
                      placeholder="Search"
                      value={searchText}
                      onChange={(event) => setSearchText(event.target.value)}
                    />
                    <button type="submit" aria-label="Search ideas" title="Search ideas">⌕</button>
                    <button type="button" aria-label="New manual idea" title="New manual idea" onClick={() => setManualModalOpen(true)}>+</button>
                    <button type="button" aria-label="Collect strategy ideas" title="Collect strategy ideas" onClick={() => void runCollect()} disabled={collecting}>↓</button>
                  </form>
                  <div className={styles.filterRow}>
                    <select value={filters.status} onChange={(event) => setFilters({ ...filters, status: event.target.value })}>
                      <option value="">All status</option>
                      <option value="collected">Collected</option>
                      <option value="evaluated">Evaluated</option>
                      <option value="duplicate">Duplicate</option>
                      <option value="llm_disabled">LLM disabled</option>
                      <option value="llm_not_configured">LLM not configured</option>
                      <option value="llm_request_failed">LLM failed</option>
                      <option value="user_watch">User watch</option>
                      <option value="user_review">User review</option>
                      <option value="user_reject">User reject</option>
                    </select>
                    <select value={filters.sourceType} onChange={(event) => setFilters({ ...filters, sourceType: event.target.value })}>
                      <option value="">All sources</option>
                      <option value="manual">Manual</option>
                      <option value="github">GitHub</option>
                      <option value="youtube">YouTube</option>
                      <option value="reddit">Reddit</option>
                      <option value="tradingview">TradingView</option>
                    </select>
                  </div>
                </div>
                <div className={styles.ideaScroll} ref={listScrollRef} onScroll={handleListScroll}>
                  {sources.map((source) => (
                    <div key={source.sourceId} className={source.sourceId === selected?.sourceId ? styles.selectedItem : styles.item}>
                      <button type="button" className={styles.itemMain} onClick={() => setSelectedId(source.sourceId)}>
                        <strong>{source.title}</strong>
                        <span>Imported {formatDateTime(source.collectedAt)}</span>
                        <span className={styles.sourcePill}>
                          <SourceIcon sourceType={source.sourceType} />
                          {source.sourceType}
                        </span>
                        <span className={styles.statusPill}>
                          {statusBadgeText(source.processingStatus)}
                          {scoreNumber(source.latestEvaluation, 'overallScore') ? <b>{scoreNumber(source.latestEvaluation, 'overallScore')}</b> : null}
                        </span>
                      </button>
                      <button
                        type="button"
                        className={styles.deleteIdeaButton}
                        aria-label={`Delete ${source.title}`}
                        onClick={(event) => {
                          event.stopPropagation();
                          setDeleteTarget(source);
                        }}
                      >
                        x
                      </button>
                    </div>
                  ))}
                  {loadingMore ? <div className={styles.loadingMore}>Loading more...</div> : null}
                  {!loading && !sources.length ? <div className={styles.empty}>No strategy ideas yet.</div> : null}
                </div>
              </>
            ) : (
              <div className={styles.runHistory}>
                {collectRuns.length ? collectRuns.map((run) => (
                  <button key={run.runId} type="button" onClick={() => { selectCollectRun(run); setCollectModalOpen(true); }}>
                    <strong>{runKindLabel(run)} · {run.status}</strong>
                    <span>{runProgressText(run)}</span>
                  </button>
                )) : <div className={styles.empty}>No runs yet.</div>}
              </div>
            )}
          </div>
          <div className={styles.detail}>
            {selected ? (
              <>
                <h3>{selected.title}</h3>
                {selectedDescriptionBlocks.length ? (
                  <div className={styles.markdownPanel}>
                    <MarkdownContent blocks={selectedDescriptionBlocks} />
                  </div>
                ) : (
                  <div className={styles.markdownParagraph}>
                    <InlineMediaContent text={String(selected.source.description || '')} />
                  </div>
                )}
                {selected.url ? (
                  <p className={styles.sourceLink}>
                    <a href={selected.url} target="_blank" rel="noreferrer">Open source</a>
                  </p>
                ) : null}
                {selectedYoutubeEmbedUrl ? (
                  <div className={styles.videoEmbed}>
                    <iframe
                      src={selectedYoutubeEmbedUrl}
                      title={selected.title}
                      allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share"
                      allowFullScreen
                    />
                  </div>
                ) : null}
                {selectedMediaUrls.length ? (
                  <div className={styles.mediaLinks}>
                    <span>Media</span>
                    {selectedMediaUrls.map((url) => (
                      <MediaLink key={url} url={url} />
                    ))}
                  </div>
                ) : null}
                <div className={styles.metaGrid}>
                  <span>Source ID</span>
                  <strong>{selected.sourceId}</strong>
                  <span>Status</span>
                  <strong>{selected.processingStatus}</strong>
                  <span>Imported</span>
                  <strong>{formatDateTime(selected.collectedAt)}</strong>
                  <span>Action</span>
                  <strong>{String(selected.latestAction?.actionType || 'none')}</strong>
                  <span>Recommended</span>
                  <strong>{String(selected.latestEvaluation?.recommendedAction || 'n/a')}</strong>
                </div>
                <div className={styles.scoreGrid}>
                  <div><span>Overall</span><strong>{scoreValue(selected.latestEvaluation, 'overallScore')}</strong></div>
                  <div><span>Research</span><strong>{scoreValue(selected.latestEvaluation, 'researchValueScore')}</strong></div>
                  <div><span>Clarity</span><strong>{scoreValue(selected.latestEvaluation, 'clarityScore')}</strong></div>
                  <div><span>Risk</span><strong>{scoreValue(selected.latestEvaluation, 'riskScore')}</strong></div>
                </div>
                <div className={styles.tags}>
                  {selected.symbolsMentioned.map((item) => <span key={item}>{item}</span>)}
                  {selected.timeframesMentioned.map((item) => <span key={item}>{item}</span>)}
                </div>
                <div className={styles.actions}>
                  <button
                    type="button"
                    onClick={() => void crawlSource(selected)}
                    disabled={!selected.url || crawlingSourceId === selected.sourceId}
                  >
                    {crawlingSourceId === selected.sourceId ? 'Crawling...' : 'Crawl'}
                  </button>
                  <button type="button" onClick={() => void runEvaluation(selected.sourceId)}>Evaluate</button>
                  {selected.processingStatus === 'user_watch' ? (
                    <button type="button" onClick={() => void applyAction(selected.sourceId, 'unwatch')}>Unwatch</button>
                  ) : (
                    <button type="button" onClick={() => void applyAction(selected.sourceId, 'watch')}>Watch</button>
                  )}
                  <button type="button" title="Mark for manual review" onClick={() => void applyAction(selected.sourceId, 'review')}>Mark Review</button>
                  <button type="button" onClick={() => void applyAction(selected.sourceId, 'reject')}>Reject</button>
                  {selected.sourceType === 'youtube' ? (
                    <button
                      type="button"
                      onClick={() => void generateSubtitles(selected)}
                      disabled={generatingSubtitlesId === selected.sourceId}
                    >
                      {generatingSubtitlesId === selected.sourceId ? 'Generating...' : 'Generate Sub'}
                    </button>
                  ) : null}
                  <button type="button" onClick={() => setNoteModalOpen(true)}>Add Note</button>
                  <button type="button" onClick={() => setDuplicateModalOpen(true)}>Mark Duplicate</button>
                  <button type="button" onClick={() => setPresetModalOpen(true)}>Generate Preset</button>
                </div>
                {selected.sourceType === 'github' ? (
                  <div className={styles.readmePanel}>
                    <h4>README</h4>
                    {selectedReadmeBlocks.length ? (
                      <div className={styles.readmeContent}>
                        <MarkdownContent blocks={selectedReadmeBlocks} />
                      </div>
                    ) : (
                      <div className={styles.empty}>README not available.</div>
                    )}
                  </div>
                ) : null}
                <pre>{jsonText({ evaluation: selected.latestEvaluation, action: selected.latestAction, source: selected.source })}</pre>
              </>
            ) : (
              <div className={styles.empty}>No strategy ideas yet.</div>
            )}
          </div>
        </div>
      )}
      {manualModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={manualModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void submitManualIdea(); }}>
            <div className={styles.modalHeader}>
              <h3>New Manual Idea</h3>
              <button type="button" aria-label="Close" onClick={() => setManualModalOpen(false)}>×</button>
            </div>
            <textarea
              className={styles.manualInput}
              placeholder={'Paste a markdown idea, or paste one URL per line'}
              value={manualInput}
              onChange={(event) => setManualInput(event.target.value)}
            />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setManualModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>{manualInputIsUrlBatch ? 'Save Ideas' : 'Save idea'}</button>
            </div>
          </form>
        </div>
      ) : null}
      {selected && noteModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={noteModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void addNote(selected.sourceId); }}>
            <div className={styles.modalHeader}>
              <h3>Add Note</h3>
              <button type="button" aria-label="Close" onClick={() => setNoteModalOpen(false)}>×</button>
            </div>
            <textarea placeholder="Add note" value={noteText} onChange={(event) => setNoteText(event.target.value)} />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setNoteModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>Save note</button>
            </div>
          </form>
        </div>
      ) : null}
      {selected && duplicateModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={duplicateModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void markDuplicate(selected.sourceId); }}>
            <div className={styles.modalHeader}>
              <h3>Mark Duplicate</h3>
              <button type="button" aria-label="Close" onClick={() => setDuplicateModalOpen(false)}>×</button>
            </div>
            <input placeholder="Duplicate of source id" value={duplicateOfSourceId} onChange={(event) => setDuplicateOfSourceId(event.target.value)} />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setDuplicateModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>Mark duplicate</button>
            </div>
          </form>
        </div>
      ) : null}
      {selected && presetModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={presetModalDismiss.handleBackdropClick}>
          <form className={styles.modal} onSubmit={(event) => { event.preventDefault(); void generatePreset(selected); }}>
            <div className={styles.modalHeader}>
              <h3>Generate Preset</h3>
              <button type="button" aria-label="Close" onClick={() => setPresetModalOpen(false)}>×</button>
            </div>
            <input placeholder="Preset id optional" value={presetDraft.presetId} onChange={(event) => setPresetDraft({ ...presetDraft, presetId: event.target.value })} />
            <input placeholder="Preset name" value={presetDraft.name} onChange={(event) => setPresetDraft({ ...presetDraft, name: event.target.value })} />
            <div className={styles.modalActions}>
              <button type="button" onClick={() => setPresetModalOpen(false)}>Cancel</button>
              <button type="submit" className={styles.primary}>Generate Preset</button>
            </div>
          </form>
        </div>
      ) : null}
      {deleteTarget ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={deleteConfirmModalDismiss.handleBackdropClick}>
          <form className={styles.confirmModal} onSubmit={(event) => { event.preventDefault(); void confirmDeleteSource(); }}>
            <div className={styles.modalHeader}>
              <h3>Delete Idea</h3>
              <button type="button" aria-label="Close" onClick={() => setDeleteTarget(null)}>×</button>
            </div>
            <p>Delete this idea?</p>
            <strong>{deleteTarget.title}</strong>
            <div className={styles.modalActions}>
              <button type="submit" className={styles.danger} autoFocus disabled={deletingSourceId === deleteTarget.sourceId}>
                {deletingSourceId === deleteTarget.sourceId ? 'Deleting...' : 'Delete'}
              </button>
              <button type="button" onClick={() => setDeleteTarget(null)} disabled={deletingSourceId === deleteTarget.sourceId}>
                Cancel
              </button>
            </div>
          </form>
        </div>
      ) : null}
      {collectModalOpen ? (
        <div className={styles.modalBackdrop} role="presentation" onClick={collectModalDismiss.handleBackdropClick}>
          <div className={styles.modal}>
            <div className={styles.modalHeader}>
              <h3>{activeCollectRun ? `${runKindLabel(activeCollectRun)} Progress` : 'Run Progress'}</h3>
              <button type="button" aria-label="Close" onClick={() => setCollectModalOpen(false)}>×</button>
            </div>
            {activeCollectRun ? (
              <>
                <div className={styles.metaGrid}>
                  <span>Run</span>
                  <strong>{activeCollectRun.runId}</strong>
                  <span>Status</span>
                  <strong>{activeCollectRun.status}</strong>
                  <span>Sources</span>
                  <strong>{activeCollectRun.sourcesRequested.join(', ') || 'none'}</strong>
                  <span>Results</span>
                  <strong>{runProgressText(activeCollectRun)}</strong>
                </div>
                <div className={styles.collectItems}>
                  {activeCollectRun.items.length ? activeCollectRun.items.map((item, index) => (
                    <div key={item.sourceId || `${item.sourceType}-${item.url || 'missing'}-${index}`}>
                      <span>{item.sourceType} · {item.status}</span>
                      <strong>{item.title || item.url || 'untitled'}</strong>
                      {item.url ? <a href={item.url} target="_blank" rel="noreferrer">{item.url}</a> : null}
                      {item.textSummary ? <p>{item.textSummary}</p> : null}
                      {item.error ? <p className={styles.feedbackError}>{item.error}</p> : null}
                    </div>
                  )) : (
                    <div className={styles.empty}>{collecting ? 'Collecting...' : 'No collected items in this run.'}</div>
                  )}
                </div>
                <pre>{activeCollectRun.logs.join('\n')}</pre>
              </>
            ) : (
              <div className={styles.empty}>No collect run selected.</div>
            )}
          </div>
        </div>
      ) : null}
    </section>
  );
}

type MarkdownBlock = ReturnType<typeof markdownBlocks>[number];

function MarkdownContent({ blocks }: { blocks: MarkdownBlock[] }) {
  return (
    <>
      {blocks.map((block, index) => {
        if (block.kind === 'heading') {
          const HeadingTag = (`h${Math.min(block.level ?? 3, 4)}` as 'h1' | 'h2' | 'h3' | 'h4');
          return <HeadingTag key={`${block.kind}-${index}`}>{block.text}</HeadingTag>;
        }
        if (block.kind === 'list') {
          return (
            <ul key={`${block.kind}-${index}`}>
              {(block.items ?? []).map((item, itemIndex) => (
                <li key={`${item}-${itemIndex}`}>
                  <InlineMediaContent text={item} />
                </li>
              ))}
            </ul>
          );
        }
        if (block.kind === 'code') {
          return <pre key={`${block.kind}-${index}`}>{block.text}</pre>;
        }
        return (
          <div className={styles.markdownParagraph} key={`${block.kind}-${index}`}>
            <InlineMediaContent text={block.text} />
          </div>
        );
      })}
    </>
  );
}

function InlineMediaContent({ text }: { text: string }) {
  const nodes: ReactNode[] = [];
  const pattern = /(\[([^\]]+)\]\(([^)]+)\)|https?:\/\/[^\s<>\]]+)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const markdownLabel = match[2];
    const markdownUrl = match[3];
    const rawToken = markdownUrl ?? match[0];
    const { url, trailing } = markdownUrl ? { url: rawToken, trailing: '' } : trimUrlPunctuation(rawToken);
    const decodedUrl = decodeHtmlEntities(url);
    const descriptor = mediaDescriptor(decodedUrl, markdownLabel);
    if (descriptor) {
      nodes.push(<MediaPreview key={`${decodedUrl}-${match.index}`} descriptor={descriptor} />);
    } else if (isHttpUrl(decodedUrl)) {
      nodes.push(
        <a key={`${decodedUrl}-${match.index}`} href={decodedUrl} target="_blank" rel="noreferrer">
          {markdownLabel || decodedUrl}
        </a>
      );
    } else {
      nodes.push(match[0]);
    }
    if (trailing) {
      nodes.push(trailing);
    }
    lastIndex = pattern.lastIndex;
  }
  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return <>{nodes}</>;
}

function MediaPreview({ descriptor }: { descriptor: MediaDescriptor }) {
  if (descriptor.kind === 'image') {
    return (
      <figure className={styles.mediaPreview}>
        <a href={descriptor.url} target="_blank" rel="noreferrer">
          <img src={descriptor.url} alt={descriptor.label} loading="lazy" decoding="async" referrerPolicy="no-referrer" />
        </a>
      </figure>
    );
  }
  if (descriptor.kind === 'video') {
    return (
      <figure className={styles.mediaPreview}>
        <video src={descriptor.url} controls preload="metadata" />
      </figure>
    );
  }
  return (
    <figure className={styles.mediaPreview}>
      <audio src={descriptor.url} controls preload="metadata" />
    </figure>
  );
}

function MediaLink({ url }: { url: string }) {
  const decodedUrl = decodeHtmlEntities(url);
  const descriptor = mediaDescriptor(decodedUrl);
  if (descriptor) {
    return <MediaPreview descriptor={descriptor} />;
  }
  return <a href={decodedUrl} target="_blank" rel="noreferrer">{decodedUrl}</a>;
}

function SourceIcon({ sourceType }: { sourceType: string }) {
  if (sourceType === 'github') {
    return (
      <svg viewBox="0 0 16 16" aria-hidden="true" focusable="false">
        <path
          fill="currentColor"
          d="M8 1.3a6.7 6.7 0 0 0-2.1 13c.3.1.4-.1.4-.3v-1.1c-1.8.4-2.1-.7-2.1-.7-.3-.7-.7-.9-.7-.9-.6-.4 0-.4 0-.4.6 0 1 .7 1 .7.6 1 1.6.7 1.9.5.1-.4.2-.7.4-.9-1.4-.2-2.9-.7-2.9-3.2 0-.7.2-1.3.7-1.8-.1-.2-.3-.9.1-1.8 0 0 .6-.2 1.9.7.5-.2 1.1-.2 1.7-.2s1.1.1 1.7.2c1.3-.9 1.9-.7 1.9-.7.4.9.2 1.6.1 1.8.4.5.7 1.1.7 1.8 0 2.5-1.5 3-2.9 3.2.2.2.4.6.4 1.2V14c0 .2.1.4.4.3A6.7 6.7 0 0 0 8 1.3Z"
        />
      </svg>
    );
  }
  return <span aria-hidden="true">{sourceType.slice(0, 1).toUpperCase()}</span>;
}

export default StudioResearchInboxPage;
