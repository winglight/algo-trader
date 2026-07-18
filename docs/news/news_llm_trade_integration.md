# News LLM Trade 集成说明

## 目标

- 让 `news_service` 产出的新闻交易信号，经 Redis Pub/Sub 发往 `strategy_service`。
- 在 `strategy_service` 中绑定 `news_llm_trade` 策略模板，把信号转成标准下单意图。
- 保持链路约束不变：`news_service -> strategy_service -> risk_service -> orders_service`。

## 当前链路

1. `news_service` 从新闻源抓取新闻，并在 `News LLM Trade` 页面执行模板测试或定时生成。
2. LLM 输出会被标准化为 `NewsLlmSignalEntry`。
3. `news_service` 将信号写入 `news_trade_signal` 表，并发布到 Redis 频道。
4. `strategy_service` 订阅该频道，把信号交给 `NewsLlmTradeStrategy`。
5. 策略模板校验 `symbol / action / quantity / slippage` 后，产出标准 `StrategySignal`，再进入策略执行主链路。

## 配置边界

- news 服务自己的业务配置保存在 `data/news/news_config.json`
- News LLM 运行记录保存在 `data/news/news_llm_runs.json`
- 通用 LLM provider 配置与 prompt 模板统一由 `packages/ati-shared-sdk/src/ati_shared_sdk/llm` 模块维护
- news 服务不再冗余保存 LLM 地址、token、模板正文

`news_config.json` 当前承载：

- 新闻订阅 `subscriptions`
- 每个订阅的 `symbol / enabled / intervalMinutes / cron`
- news 业务侧的 `activePromptId`
- 可选的 `marketData / positionData` 覆盖数据

## Prompt 模板命名规则

从现在开始，通用 LLM 模板按以下维度管理：

- `module`
- `group`
- `id`

约束：

- 唯一键为 `module + id`
- `group` 仅用于分类和展示，不参与唯一性判断
- news 服务的模板统一使用 `module = news`
- 新闻交易信号模板使用 `group = trade`
- 新闻情绪分析模板使用 `group = sentiment`

这意味着：

- news 服务只能维护 `module = news` 下的模板
- 删除、覆盖模板时，必须按 `module + id` 定位，不能再按全局 `id` 操作
- 不同服务即使使用相同的 `id`，只要 `module` 不同，就不会互相误伤

相关代码：

- 信号生成与发布：[src/news_service/news_llm_workflow.py](/Users/chenyu/work/opensource/algo-trader/src/news_service/news_llm_workflow.py)
- 策略模板：[src/strategies/news_llm_trade_strategy.py](/Users/chenyu/work/opensource/algo-trader/src/strategies/news_llm_trade_strategy.py)
- Strategy 服务订阅入口：[src/strategy_service/application.py](/Users/chenyu/work/opensource/algo-trader/src/strategy_service/application.py)

## Redis 频道约定

- News 服务发布频道：`NEWS_SERVICE_TRADE_SIGNAL_CHANNEL`
- 默认值：`news_service.trade_signals`
- Strategy 服务订阅配置：`STRATEGY_NEWS_TRADE_SIGNAL_CHANNEL`
- 两边必须保持一致。

发布到 Redis 的消息结构：

```json
{
  "type": "news_trade_signal",
  "signal_id": "uuid",
  "symbol": "NQ",
  "action": "buy|sell|hold",
  "qty": 1,
  "sl": null,
  "tp": null,
  "confidence": 0.64,
  "prompt_id": "news-llm-trade-default",
  "strategy": "LLM 给出的理由",
  "requested_symbol": "NQ"
}
```

说明：

- `hold` 也会被记录，但策略侧通常不会产生命令型订单。
- `qty/sl/tp` 允许为空；若为空，策略模板会使用自身默认参数或只保留观测事件。

## 如何在系统中增加新闻策略

### 1. 确认策略模板已可加载

仓库中已有模板类：

- `src.strategies.news_llm_trade_strategy:NewsLlmTradeStrategy`

并已在策略注册表中暴露：

- [src/strategies/__init__.py](/Users/chenyu/work/opensource/algo-trader/src/strategies/__init__.py)

如果要新增自定义新闻策略，不要直接改 `news_service`。应新增一个新的策略模板类，放在 `src/strategies/`，并通过 `strategy_type` 区分。

### 2. 配置 Strategy 服务订阅频道

确认以下配置：

```env
STRATEGY_NEWS_TRADE_SIGNAL_CHANNEL=news_service.trade_signals
```

同时 News 服务需要：

```env
NEWS_SERVICE_TRADE_SIGNAL_CHANNEL=news_service.trade_signals
```

### 3. 在策略中心创建策略实例

需要创建一个 `strategy_type = news_llm_trade` 的策略实例，并填写至少以下参数：

- `symbol`
- `default_quantity`
- `allowed_actions`
- `symbol_whitelist`
- `max_slippage_bps`

推荐最小配置：

```json
{
  "strategy_type": "news_llm_trade",
  "name": "News LLM NQ",
  "enabled": true,
  "parameters": {
    "symbol": "NQ",
    "default_quantity": 1,
    "allowed_actions": ["BUY", "SELL", "CLOSE"],
    "symbol_whitelist": ["NQ", "MNQ"],
    "max_slippage_bps": 0
  }
}
```

含义：

- `symbol` 是信号没带 symbol 时的兜底值。
- `symbol_whitelist` 用于限制该策略只消费指定标的。
- `allowed_actions` 建议先只放行 `BUY / SELL`，如果还没定义 `hold -> close/ignore` 规则，不要放开其它动作。

### 4. 启动并验证 Strategy 服务

本地命令行：

```bash
./scripts/run/backend.sh restart strategy
```

Docker：

```bash
docker compose -f docker/docker-compose.yml restart strategy-service
```

验证点：

- Strategy 服务日志中出现订阅 `news_service.trade_signals`
- 收到 `news_trade_signal` 后，有对应的策略运行日志
- 若信号被拒绝，应能看到 `missing_symbol / action_not_allowed / symbol_not_allowed` 等原因

### 5. 联调验证步骤

1. 打开 `http://127.0.0.1:5183/news-llm-trade/config`
2. 在页面上完成 `预览真实模板` 和 `发送到 AI 测试`
3. 确认页面中“解析后的交易信号”有内容
4. 触发一次真实生成接口或定时任务
5. 检查 Redis 频道是否有消息
6. 检查 Strategy 服务是否消费到消息
7. 检查后续 risk / orders 链路是否有对应记录

可用检查方式：

```bash
redis-cli SUBSCRIBE news_service.trade_signals
```

以及：

```bash
curl -sS http://127.0.0.1:8104/healthz
```

## 新闻订阅与抓取调度

新闻抓取不再依赖 `NEWS_SERVICE_SOURCES` 这类业务 env。

当前规则：

- 页面上的新闻订阅配置是唯一事实来源
- 后端会把订阅配置投影成 crawler source
- 手动“刷新新闻”和后台定时抓取都读取同一份配置
- 刷新进度通过 `news_service.jobs` WebSocket 事件推送，不允许前端轮询任务接口
- 抓取频率单位为分钟
- 抓取调度使用 crontab 风格表达式

## 附件格式

- `news.csv`: `title,published_at,symbol,content`
- `market_data.csv`: `timestamp,open,high,low,close,volume`
- `positions.csv`: `symbol,local_symbol,position,avg_cost`

默认策略：

- 默认间隔为 `30` 分钟
- 若未显式提供 cron，后端会生成 `*/30 * * * *`

对 futures symbol 的默认搜索词：

- `NQ / MNQ` -> `NQ futures`, `Nasdaq futures`, `E-mini Nasdaq 100 futures`
- `ES / MES` -> `ES futures`, `S&P 500 futures`, `E-mini S&P 500 futures`
- `RTY / M2K` -> `RTY futures`, `Russell 2000 futures`
- 其他股票 symbol -> `<SYMBOL> stock`

## 常见问题

### 1. 页面上有交易信号，但策略服务没有反应

优先检查：

- News 与 Strategy 的 Redis 频道是否一致
- Strategy 服务是否已启动并连接到同一个 Redis
- 是否真的存在已启用的 `news_llm_trade` 策略实例

### 2. 收到信号但没有下单

先看策略模板的拒绝条件：

- `symbol_not_allowed`
- `action_not_allowed`
- `invalid_quantity`
- `slippage_exceeded`
- `signal_guard_blocked`

这些都属于策略侧的正常拒绝，不是 News 服务发布失败。

### 3. `hold` 怎么处理

当前模板更适合把 `hold` 当成“记录信号但不下单”。如果你需要把 `hold` 映射成 `CLOSE` 或其它行为，应在自定义策略模板中显式定义，而不是在 `news_service` 里隐式转换。

## 推荐做法

- 先只接入一个标的，例如 `NQ`
- 先只放行 `BUY / SELL`
- `default_quantity` 固定为 1
- 开启完整日志与 Redis 订阅观测
- 等链路稳定后，再扩到多标的和多模板
