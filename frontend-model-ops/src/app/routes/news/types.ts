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
