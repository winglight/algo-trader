# Exit Engine 模块设计（前后端）

## 1. 后端模块

### 1.1 Risk Service
文件：`src/risk_service/service.py`
- 新增能力：
  - `record_strategy_intent(payload)`
  - `list_strategy_intents(symbol, limit)`
  - `exit_engine_summary(symbol, limit)`
- 新增内存状态：
  - 意图缓存 `self._exit_intents`
  - 日志缓存 `self._exit_logs`
  - 统计缓存 `self._exit_symbol_stats`

### 1.2 Risk Service 路由
文件：`src/risk_service/routes/exit_engine.py`
- `GET /risk/exit/summary`：资产状态+统计+日志+意图。
- `GET /risk/exit/intents`：退出意图列表。
- `POST /risk/exit/intents`：写入退出意图。
- `POST /risk/exit/settings`：资产退出设置维护。

### 1.3 Gateway 代理
文件：`src/server/risk.py`, `src/server/routes/risk.py`
- 增加 Exit Engine schema 与 client 方法。
- 暴露 API：
  - `/risk/exit/summary`
  - `/risk/exit/intents`
  - `/risk/exit/settings`

### 1.4 策略侧约束（阶段一）
- `src/strategy/guardrails.py`
  - 默认 `manage_position_exits=false`。
- `src/strategies/candle.py`
  - 默认 `use_base_exit=false`。
- `src/strategies/dom_momentum_strategy.py`
  - 不再因 `exit_mode` 压制反向信号。
  - `use_risk_service_exit=true` 时，`close_position` 信号不直接生成订单，改委托 risk。

## 2. 前端模块

### 2.1 API 层
文件：`frontend/src/services/riskApi.ts`
- 新增：
  - `fetchExitEngineSummary`
  - `saveExitSettings`
  - `publishExitIntent`

### 2.2 页面层
文件：`frontend/src/pages/ExitEnginePage.tsx`
- 功能：
  - 资产退出设置维护表单（SL/TP/offset/enable）。
  - 资产运行状态表（持仓、最新价、SL/TP）。
  - 统计卡片（处理信号、价格更新、触发/拦截/阻断订单）。
  - 风控/退出日志列表。

### 2.3 路由与导航
文件：`frontend/src/router/index.tsx`, `frontend/src/components/navigation/SideNavigation.tsx`
- 新增页面路由：`/exit-engine`。
- 左侧导航新增入口：`Exit Engine`。

## 3. 运维观测
- 关键接口：
  - `GET /risk/exit/summary?symbol=MES`
- 关注字段：
  - `items[].settings.stop_loss_price/take_profit_price`
  - `items[].runtime.position_qty/market_price`
  - `items[].stats.triggered_orders/intercepted_orders/blocked_orders`
  - `logs[]`
