import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import TrendLayout from './layouts/TrendLayout';
import NewsLayout from './layouts/NewsLayout';
import TrendOverview from './routes/trend/TrendOverview';
import NewsDashboard from './routes/news/NewsDashboard';

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Navigate to="/trend" replace />} />
        <Route path="/trend" element={<TrendLayout />}>
          <Route index element={<TrendOverview />} />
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
