export interface NewsItem {
  id: string;
  source: string;
  title: string;
  summary: string;
  symbols: string[];
  sentiment: number;
  published_at: string;
}

export interface NewsQueryResponse {
  items: NewsItem[];
  total: number;
}

export interface TrainJobResponse {
  status: string;
  job_id: string;
}

export interface ModelMetadata {
  version: string;
  registered_at: string;
  description?: string | null;
  metrics: Record<string, number>;
}

export interface SymbolHeatEntry {
  symbol: string;
  articles: number;
  avg_sentiment: number;
}

export interface NewsHeadlineSummary {
  id: string;
  title: string;
  sentiment: number;
  published_at: string;
  source: string;
  symbols: string[];
}

export interface SentimentSignalSummary {
  id: string;
  probability: number;
  rating: number;
  symbols: string[];
  model_version: string;
  created_at: string;
}

export interface NewsOverviewResponse {
  active_model?: ModelMetadata | null;
  symbol_heat: SymbolHeatEntry[];
  top_headlines: NewsHeadlineSummary[];
  recent_signals: SentimentSignalSummary[];
  pending_training_jobs: number;
  label_distribution?: { label: string; count: number; ratio: number }[];
}

export interface PredictionSignal {
  id: string;
  text: string;
  probability: number;
  rating: number;
  symbols: string[];
  model_version: string;
  created_at: string;
  published_at?: string | null;
}

export interface PredictionResponse {
  model_version: string;
  signals: PredictionSignal[];
}

export interface RecentSignalsResponse {
  signals: PredictionSignal[];
}

export interface CreatedTrainingJob {
  id: string;
  dataset: string;
  notes?: string | null;
  hyperparameters?: Record<string, unknown> | null;
  source: string;
}

export interface NewsSourceRuntimeStatus {
  last_run_at?: string | null;
  last_success_at?: string | null;
  last_error?: string | null;
  last_error_class?: string | null;
  last_items_count: number;
  last_ingested_count: number;
  last_latency_ms: number;
  avg_latency_ms: number;
  total_runs: number;
  total_errors: number;
  empty_runs: number;
  healthy: boolean;
}

export interface NewsSourceConfig {
  source_id: string;
  type: string;
  enabled: boolean;
  schedule: Record<string, unknown>;
  params: Record<string, unknown>;
  runtime_status: NewsSourceRuntimeStatus;
  interval_seconds: number;
  name?: string | null;
}

export interface NewsSourcesResponse {
  sources: NewsSourceConfig[];
}

export interface NewsSourceTestSample {
  source: string;
  title: string;
  summary: string;
  symbols: string[];
  sentiment: number;
  published_at: string;
}

export interface NewsSourceTestResponse {
  source_id: string;
  source_type: string;
  status: 'success' | 'empty' | 'error';
  message: string;
  fetched_count: number;
  ingested_count: number;
  latency_ms: number;
  error_class?: string | null;
  error_message?: string | null;
  diagnostics: Record<string, unknown>;
  runtime_status: NewsSourceRuntimeStatus;
  samples: NewsSourceTestSample[];
}
