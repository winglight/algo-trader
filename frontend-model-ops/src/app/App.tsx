import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import TrendLayout from './layouts/TrendLayout';
import NewsLayout from './layouts/NewsLayout';
import NewsLlmTradeLayout from './layouts/NewsLlmTradeLayout';
import TrendOverview from './routes/trend/TrendOverview';
import DatasetWorkbench from './routes/trend/DatasetWorkbench';
import JobCreationWizard from './routes/trend/JobCreationWizard';
import TemplateManager from './routes/trend/TemplateManager';
import ExperimentDashboard from './routes/trend/ExperimentDashboard';
import ModelComparison from './routes/trend/ModelComparison';
import ModelLedger from './routes/trend/ModelLedger';
import ObservabilityCenter from './routes/trend/ObservabilityCenter';
import NewsDashboard from './routes/news/NewsDashboard';
import NewsLlmTradeConfigPage from './routes/news-llm-trade/ConfigPage';
import NewsLlmTradeNewsListPage from './routes/news-llm-trade/NewsListPage';
import NewsLlmTradeLogsPage from './routes/news-llm-trade/LlmLogsPage';
import NewsLlmTradeSignalsPage from './routes/news-llm-trade/TradeSignalsPage';

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Navigate to="/trend" replace />} />
        <Route path="/trend" element={<TrendLayout />}>
          <Route index element={<TrendOverview />} />
          <Route path="datasets" element={<DatasetWorkbench />} />
          <Route path="jobs/new" element={<JobCreationWizard />} />
          <Route path="templates" element={<TemplateManager />} />
          <Route path="experiments" element={<ExperimentDashboard />} />
          <Route path="models" element={<ModelComparison />} />
          <Route path="models/list" element={<ModelLedger />} />
          <Route path="observability" element={<ObservabilityCenter />} />
        </Route>
        <Route path="/news" element={<NewsLayout />}>
          <Route index element={<NewsDashboard />} />
        </Route>
        <Route path="/news-llm-trade" element={<NewsLlmTradeLayout />}>
          <Route index element={<Navigate to="config" replace />} />
          <Route path="config" element={<NewsLlmTradeConfigPage />} />
          <Route path="news" element={<NewsLlmTradeNewsListPage />} />
          <Route path="logs" element={<NewsLlmTradeLogsPage />} />
          <Route path="signals" element={<NewsLlmTradeSignalsPage />} />
        </Route>
        <Route path="*" element={<Navigate to="/trend" replace />} />
      </Routes>
    </BrowserRouter>
  );
}

export default App;
