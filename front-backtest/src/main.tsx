import React from 'react';
import ReactDOM from 'react-dom/client';
import { Provider } from 'react-redux';
import { BrowserRouter } from 'react-router-dom';
import { App } from './App';
import { store } from '@store/index';
import '@styles/global.css';
import installBacktestDirectStreamOverride from '@services/backtestStreamOverride';

// 安装 WebSocket 直连覆盖：使用 /api/backtests/{runId}/stream
installBacktestDirectStreamOverride();

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <Provider store={store}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </Provider>
  </React.StrictMode>
);