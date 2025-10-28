import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import TrendLayout from './layouts/TrendLayout';
import NewsLayout from './layouts/NewsLayout';
import TrendOverview from './routes/trend/TrendOverview';
import DatasetWorkbench from './routes/trend/DatasetWorkbench';
import JobCreationWizard from './routes/trend/JobCreationWizard';
import TemplateManager from './routes/trend/TemplateManager';
import ExperimentDashboard from './routes/trend/ExperimentDashboard';
import ModelComparison from './routes/trend/ModelComparison';
import ObservabilityCenter from './routes/trend/ObservabilityCenter';
import NewsDashboard from './routes/news/NewsDashboard';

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
          <Route path="observability" element={<ObservabilityCenter />} />
        </Route>
        <Route path="/news" element={<NewsLayout />}>
          <Route index element={<NewsDashboard />} />
        </Route>
        <Route path="*" element={<Navigate to="/trend" replace />} />
      </Routes>
    </BrowserRouter>
  );
}

export default App;
