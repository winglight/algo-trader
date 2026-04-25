你的设计**可行，而且我认为比“完整 Agent Runtime + 多工具系统”的方案更适合第一版落地**。

它的核心优点是：

1. **边界清晰**：Agent 只负责理解自然语言、生成 preset、调用 Strategy Studio 接口推进流程。
2. **安全性高**：不直接碰 market-data、orders、risk、simulation 等底层交易服务。
3. **可复用性强**：生成的是 preset，而不是一次性 workflow，便于重复生成、版本迭代、研究测试。
4. **前端集成轻量**：一个浮动聊天框可以嵌入多个页面。
5. **后续可扩展**：未来可以增加其他 agent，比如运维 Agent、新闻 Agent、审计 Agent，但现在先聚焦 Strategy Studio Agent。

我建议你把它定位为：

> **Strategy Studio Agent = 对话式策略 preset 生成器 + Studio 工作流编排助手。**

---

# 1. 推荐总体架构

你现在的方案可以简化成下面这样：

```text
浏览器页面
  ├── Strategy Studio 页面
  ├── Backtest 页面
  ├── Control UI 页面
  └── 其他页面
        │
        │ 引入 agent-widget.js
        ▼
浮动 Agent 对话框
        │
        ▼
agent-service 后端
  ├── 静态文件服务
  │   ├── agent-widget.js
  │   ├── agent-chat.html
  │   └── agent-chat.css
  │
  ├── 对话 API
  │   ├── /api/agent/chat
  │   ├── /api/agent/sessions
  │   └── /api/agent/actions
  │
  ├── LLM 调用模块
  │   ├── OpenAI / Claude / Gemini
  │   ├── Ollama / vLLM
  │   └── OpenAI-compatible endpoint
  │
  ├── Prompt 模板管理
  │   ├── system prompt
  │   ├── preset generation prompt
  │   ├── yaml repair prompt
  │   └── workflow operation prompt
  │
  └── Strategy Studio Client
      ├── import_preset()
      ├── list_presets()
      ├── generate_workflow_from_preset()
      ├── run_workflow()
      ├── bind_workflow_to_strategy()
      └── deploy_strategy()
```

关键点：

**Agent 不直接调用交易底层服务。**
它只调用 Strategy Studio 暴露出来的业务接口。

也就是说，Agent 眼里的工具不是：

```text
market-data
risk-service
orders-service
simulation-service
```

而是：

```text
Strategy Studio API
```

这非常合理。

---

# 2. Agent Service 的职责边界

这个独立服务建议命名为：

```text
agent-service
```

或者更明确一点：

```text
strategy-agent-service
```

但为了以后扩展其他 agent，我建议用通用名称：

```text
agent-service
```

内部用不同 agent type 区分：

```text
strategy_studio_agent
ops_agent
news_agent
audit_agent
```

第一版只实现：

```text
strategy_studio_agent
```

---

## 2.1 Agent Service 负责什么？

| 能力                             | 是否由 Agent Service 负责 |
| ------------------------------ | -------------------: |
| 提供浮动聊天框 JS                     |                    是 |
| 提供独立聊天页面                       |                    是 |
| 管理对话 session                   |                    是 |
| 调用 AI 服务                       |                    是 |
| 解析用户策略需求                       |                    是 |
| 生成 preset YAML                 |                    是 |
| 修复 YAML 格式                     |                    是 |
| 调用 Strategy Studio 导入 preset   |                    是 |
| 调用 Strategy Studio 生成 workflow |                    是 |
| 调用 Strategy Studio 运行 workflow |                    是 |
| 调用 Strategy Studio 绑定策略        |                    是 |
| 调用 Strategy Studio 部署策略        |           可以，但必须用户确认 |
| 直接读行情数据                        |                    否 |
| 直接运行回测逻辑                       |                    否 |
| 直接调用订单服务                       |                    否 |
| 直接修改风控服务                       |                    否 |

---

# 3. 为什么“生成 preset”比“直接生成 workflow”更好？

你的判断是对的。

直接生成 workflow 的问题是：

1. workflow 更像一次性运行实例。
2. 用户测试时容易改坏、删掉、覆盖。
3. 很难形成策略模板资产。
4. 不利于版本管理。
5. 不利于复用同一个策略想法生成不同 workflow。
6. 不利于以后做 preset marketplace。

而 preset 更像：

> 策略工作流的可复用蓝图。

更适合作为 Agent 的输出产物。

推荐关系是：

```text
自然语言策略描述
  ↓
Strategy Preset YAML
  ↓
导入 Strategy Studio
  ↓
基于 Preset 生成 Workflow
  ↓
运行 Workflow
  ↓
绑定 Strategy
  ↓
Paper 部署
  ↓
Live 部署，后续再说
```

---

# 4. 推荐数据对象关系

建议把几个概念分清楚。

```text
Preset
  是模板，长期保存，可重复使用。

Workflow
  是根据 Preset 生成的具体流程实例，可运行、可修改。

Workflow Run
  是一次 workflow 执行记录。

Strategy Binding
  是把 workflow 绑定到某个策略 runner / 策略配置。

Deployment
  是把绑定后的策略部署到 paper/live 环境。
```

可以这样理解：

```text
Preset = 菜谱
Workflow = 按菜谱准备的一次烹饪流程
Workflow Run = 这次真正做菜的过程
Strategy Binding = 把这道菜加入餐厅菜单
Deployment = 让厨房正式开始供应
```

---

# 5. Agent 的核心调用流程

下面是你方案下最重要的完整流程。

---

## 5.1 用户输入

用户在浮动对话框里输入：

```text
我想做一个 MNQ 5m 趋势策略。
条件是 ADX > 40，HMA 斜率向上，只做多。
只在美股开盘后前 2 小时交易。
每天最多 3 笔。
止损 ATR 1.5，止盈 RR2。
先作为 paper 策略测试。
```

---

## 5.2 Agent 解析意图

Agent 首先不直接生成 YAML，而是生成一个中间结构：

```json
{
  "intent_type": "create_strategy_preset",
  "strategy": {
    "name": "MNQ ADX HMA Long Trend",
    "symbol": "MNQ",
    "asset_class": "futures",
    "timeframe": "5m",
    "direction": "long_only",
    "entry_logic": [
      {
        "type": "indicator_condition",
        "indicator": "ADX",
        "operator": ">",
        "value": 40
      },
      {
        "type": "indicator_condition",
        "indicator": "HMA_SLOPE",
        "operator": ">",
        "value": 0
      }
    ],
    "session_filter": {
      "market": "US",
      "window": "first_2_hours_after_open"
    },
    "risk": {
      "max_trades_per_day": 3,
      "stop_loss": {
        "type": "ATR_MULTIPLE",
        "multiple": 1.5
      },
      "take_profit": {
        "type": "R_MULTIPLE",
        "multiple": 2
      }
    },
    "deployment_target": "paper"
  },
  "missing_fields": []
}
```

为什么需要这一步？

因为自然语言直接到 YAML，错误率高。
推荐流程是：

```text
自然语言
  ↓
Strategy Intent JSON
  ↓
Preset YAML
```

这样更稳定，也方便你调试 prompt。

---

## 5.3 Agent 生成 preset YAML

然后 Agent 根据你的 preset schema 生成 YAML。

示例：

```yaml
preset:
  id: mnq_adx_hma_long_trend_v1
  name: MNQ ADX HMA Long Trend
  version: 1.0.0
  description: >
    Long-only MNQ 5m trend-following strategy using ADX strength filter
    and HMA slope direction filter.

  tags:
    - futures
    - MNQ
    - trend-following
    - intraday
    - generated-by-agent

  lifecycle:
    status: draft
    generated_by: strategy_studio_agent
    requires_review: true
    default_target: paper

  parameters:
    symbol:
      type: string
      default: MNQ
      required: true

    timeframe:
      type: string
      default: 5m
      required: true

    adx_period:
      type: integer
      default: 14
      min: 2
      max: 100

    adx_threshold:
      type: number
      default: 40
      min: 1
      max: 100

    hma_period:
      type: integer
      default: 55
      min: 2
      max: 200

    atr_period:
      type: integer
      default: 14
      min: 2
      max: 100

    stop_loss_atr_multiple:
      type: number
      default: 1.5
      min: 0.1
      max: 10

    take_profit_r_multiple:
      type: number
      default: 2.0
      min: 0.1
      max: 10

    max_trades_per_day:
      type: integer
      default: 3
      min: 1
      max: 20

  workflow:
    nodes:
      - id: market_data
        type: data.bars
        name: MNQ 5m Bars
        config:
          symbol: "{{ parameters.symbol }}"
          timeframe: "{{ parameters.timeframe }}"

      - id: adx
        type: indicator.adx
        name: ADX
        inputs:
          bars: market_data.output
        config:
          period: "{{ parameters.adx_period }}"

      - id: hma
        type: indicator.hma
        name: HMA
        inputs:
          bars: market_data.output
        config:
          period: "{{ parameters.hma_period }}"

      - id: hma_slope
        type: indicator.slope
        name: HMA Slope
        inputs:
          series: hma.output
        config:
          method: difference
          lookback: 1

      - id: session_filter
        type: filter.session
        name: US Open First 2 Hours
        inputs:
          bars: market_data.output
        config:
          market: US
          window: first_2_hours_after_open

      - id: signal
        type: signal.condition
        name: Long Entry Signal
        inputs:
          bars: market_data.output
          adx: adx.output
          hma_slope: hma_slope.output
          session: session_filter.output
        config:
          direction: long
          all:
            - left: adx.value
              operator: ">"
              right: "{{ parameters.adx_threshold }}"
            - left: hma_slope.value
              operator: ">"
              right: 0
            - left: session.allowed
              operator: "=="
              right: true

      - id: risk
        type: risk.intraday
        name: Intraday Risk
        inputs:
          signal: signal.output
          bars: market_data.output
        config:
          max_trades_per_day: "{{ parameters.max_trades_per_day }}"
          stop_loss:
            type: atr_multiple
            period: "{{ parameters.atr_period }}"
            multiple: "{{ parameters.stop_loss_atr_multiple }}"
          take_profit:
            type: r_multiple
            multiple: "{{ parameters.take_profit_r_multiple }}"

      - id: output
        type: output.trade_signal
        name: Trade Signal Output
        inputs:
          signal: signal.output
          risk: risk.output

    edges:
      - from: market_data
        to: adx
      - from: market_data
        to: hma
      - from: hma
        to: hma_slope
      - from: market_data
        to: session_filter
      - from: adx
        to: signal
      - from: hma_slope
        to: signal
      - from: session_filter
        to: signal
      - from: signal
        to: risk
      - from: risk
        to: output

  notes:
    assumptions:
      - ADX default period is 14 unless the user specifies otherwise.
      - HMA period defaults to 55 for intraday trend filtering.
      - The strategy is generated as paper-first and requires human review before live deployment.

    limitations:
      - This preset does not guarantee profitability.
      - It should be backtested before deployment.
```

这就是第一版的核心产物。

---

# 6. Agent 调用 Strategy Studio 的流程

Agent 生成 YAML 后，不需要自己处理 workflow 逻辑，而是调用 Studio 接口。

推荐接口流程如下：

```text
1. POST /studio/presets/validate
2. POST /studio/presets/import
3. POST /studio/workflows/from-preset
4. POST /studio/workflows/{workflow_id}/run
5. POST /studio/strategies/bind-workflow
6. POST /studio/deployments/paper
```

---

## 6.1 校验 preset

```http
POST /api/studio/presets/validate
```

请求：

```json
{
  "format": "yaml",
  "content": "preset:\n  id: ..."
}
```

返回：

```json
{
  "valid": true,
  "errors": [],
  "warnings": [
    {
      "field": "parameters.hma_period",
      "message": "HMA period was inferred as 55 because the user did not specify it."
    }
  ],
  "normalized_preset": {
    "id": "mnq_adx_hma_long_trend_v1",
    "name": "MNQ ADX HMA Long Trend"
  }
}
```

---

## 6.2 导入 preset

```http
POST /api/studio/presets/import
```

请求：

```json
{
  "format": "yaml",
  "content": "preset:\n  id: ...",
  "source": "strategy_studio_agent",
  "overwrite": false
}
```

返回：

```json
{
  "preset_id": "mnq_adx_hma_long_trend_v1",
  "version": "1.0.0",
  "status": "imported"
}
```

如果已有同名 preset，应该返回：

```json
{
  "status": "conflict",
  "existing_preset_id": "mnq_adx_hma_long_trend_v1",
  "suggested_new_id": "mnq_adx_hma_long_trend_v2"
}
```

Agent 可以询问用户：

> 已存在同名 preset，要创建 v2 版本还是覆盖？

---

## 6.3 基于 preset 生成 workflow

```http
POST /api/studio/workflows/from-preset
```

请求：

```json
{
  "preset_id": "mnq_adx_hma_long_trend_v1",
  "parameters": {
    "symbol": "MNQ",
    "timeframe": "5m",
    "adx_threshold": 40,
    "hma_period": 55,
    "max_trades_per_day": 3
  }
}
```

返回：

```json
{
  "workflow_id": "wf_mnq_adx_hma_long_20260425_001",
  "status": "created",
  "nodes_count": 8,
  "edges_count": 9
}
```

---

## 6.4 运行 workflow

```http
POST /api/studio/workflows/{workflow_id}/run
```

请求：

```json
{
  "mode": "backtest",
  "range": {
    "type": "lookback",
    "value": "3_months"
  }
}
```

返回：

```json
{
  "run_id": "wfrun_001",
  "status": "running"
}
```

然后轮询：

```http
GET /api/studio/workflow-runs/{run_id}
```

返回：

```json
{
  "run_id": "wfrun_001",
  "status": "completed",
  "summary": {
    "total_trades": 64,
    "win_rate": 0.48,
    "profit_factor": 1.32,
    "max_drawdown": -0.072
  }
}
```

---

## 6.5 绑定 workflow 到 strategy

```http
POST /api/studio/strategies/bind-workflow
```

请求：

```json
{
  "workflow_id": "wf_mnq_adx_hma_long_20260425_001",
  "strategy_name": "MNQ ADX HMA Long v1",
  "target": "paper"
}
```

返回：

```json
{
  "strategy_id": "strategy_mnq_adx_hma_long_v1",
  "status": "bound"
}
```

---

## 6.6 部署 paper strategy

```http
POST /api/studio/deployments
```

请求：

```json
{
  "strategy_id": "strategy_mnq_adx_hma_long_v1",
  "environment": "paper",
  "require_manual_confirmation": true
}
```

返回：

```json
{
  "deployment_id": "deploy_001",
  "status": "pending_confirmation"
}
```

这里必须用户确认。

---

# 7. Agent 的内部状态机

Agent 不需要复杂成多 agent，但需要有明确状态机。

```text
idle
  ↓
collecting_requirements
  ↓
generating_intent
  ↓
generating_preset_yaml
  ↓
validating_preset
  ↓
importing_preset
  ↓
creating_workflow
  ↓
running_workflow
  ↓
reviewing_result
  ↓
binding_strategy
  ↓
deployment_confirmation
  ↓
completed
```

错误状态：

```text
yaml_invalid
preset_conflict
studio_api_error
workflow_run_failed
requires_user_input
```

---

# 8. Agent Service API 设计

你可以把 agent-service 设计得很简单。

---

## 8.1 创建会话

```http
POST /api/agent/sessions
```

请求：

```json
{
  "agent_type": "strategy_studio",
  "source_page": "strategy-studio",
  "context": {
    "current_preset_id": null,
    "current_workflow_id": null
  }
}
```

返回：

```json
{
  "session_id": "agent_sess_001"
}
```

---

## 8.2 发送消息

```http
POST /api/agent/chat
```

请求：

```json
{
  "session_id": "agent_sess_001",
  "message": "我想做一个 MNQ 5m 趋势策略，ADX>40，HMA斜率向上..."
}
```

返回：

```json
{
  "reply": "我已经理解你的策略需求，并生成了 preset 草案。你可以先预览 YAML，确认后我会导入 Strategy Studio。",
  "state": "awaiting_preset_import_confirmation",
  "artifacts": [
    {
      "type": "preset_yaml",
      "name": "mnq_adx_hma_long_trend_v1.yaml",
      "content": "preset:\n  id: ..."
    }
  ],
  "actions": [
    {
      "id": "validate_preset",
      "label": "校验 Preset",
      "requires_confirmation": false
    },
    {
      "id": "import_preset",
      "label": "导入 Strategy Studio",
      "requires_confirmation": true
    }
  ]
}
```

---

## 8.3 执行动作

```http
POST /api/agent/actions
```

请求：

```json
{
  "session_id": "agent_sess_001",
  "action_id": "import_preset",
  "arguments": {
    "overwrite": false
  }
}
```

返回：

```json
{
  "status": "success",
  "reply": "Preset 已导入 Strategy Studio。是否现在基于它生成 workflow？",
  "actions": [
    {
      "id": "create_workflow_from_preset",
      "label": "生成 Workflow",
      "requires_confirmation": true
    }
  ]
}
```

---

# 9. 前端嵌入方案

你这个想法很好：后端直接提供静态 JS 和页面。

---

## 9.1 浮动组件引入方式

任何前端页面只需要加：

```html
<script
  src="http://localhost:8090/static/agent-widget.js"
  data-agent-base-url="http://localhost:8090"
  data-agent-type="strategy_studio"
  data-source-page="strategy-studio">
</script>
```

页面上出现一个浮动图标：

```text
右下角：🤖 Strategy Agent
```

点击后打开浮动窗口。

---

## 9.2 独立页面访问

同时提供：

```text
http://localhost:8090/agent
```

或者：

```text
http://localhost:8090/agent/strategy-studio
```

用于直接打开完整对话页面。

---

## 9.3 Widget 和后端通信

```text
agent-widget.js
  ↓
POST /api/agent/sessions
  ↓
POST /api/agent/chat
  ↓
POST /api/agent/actions
```

---

## 9.4 前端最小功能

浮动聊天框第一版只需要：

| 功能           | 是否必要 |
| ------------ | ---: |
| 消息输入框        |   必要 |
| 消息列表         |   必要 |
| YAML 预览      |   必要 |
| 操作按钮         |   必要 |
| 当前状态显示       |   必要 |
| 文件下载         |   可选 |
| 多 session 历史 |   可选 |
| 语音输入         |  不需要 |
| 复杂画布         |  不需要 |

---

# 10. Prompt 模板设计是核心

你说得非常对。这个方案成败的核心不是 Agent 框架，而是：

> 如何让 AI 稳定理解 Strategy Studio 的 preset 规则，并生成合法 YAML。

所以 prompt 不能是简单一句：

```text
请根据用户需求生成 workflow yaml
```

而应该分层设计。

---

# 11. 推荐 Prompt 模板体系

建议至少分 5 类 prompt。

```text
prompts/
  strategy_studio/
    01_intent_parser.md
    02_preset_yaml_generator.md
    03_yaml_repair.md
    04_studio_action_planner.md
    05_result_explainer.md
```

---

## 11.1 Intent Parser Prompt

目标：

> 把用户自然语言解析成标准 JSON，不生成 YAML。

核心要求：

* 提取 symbol、timeframe、方向、入场、出场、风控、运行目标。
* 对缺失信息使用默认值。
* 不能乱补关键交易逻辑。
* 不确定时写入 `missing_fields` 或 `assumptions`。

示例 system prompt：

```text
你是 Strategy Studio 的策略需求解析器。

你的任务是把用户的自然语言策略描述解析为 StrategyIntent JSON。

规则：
1. 只输出 JSON，不输出解释。
2. 不生成 YAML。
3. 不调用任何外部工具。
4. 如果用户没有明确说明参数，可以使用默认值，但必须写入 assumptions。
5. 如果缺少会导致策略无法生成的核心信息，写入 missing_fields。
6. 不承诺收益，不预测一定盈利。
7. 不允许生成绕过风控、无限加仓、马丁格尔加仓等高风险逻辑。
8. 默认部署目标为 paper。
```

输出 schema：

```json
{
  "intent_type": "create_strategy_preset",
  "strategy_name": "",
  "symbol": "",
  "asset_class": "stock|futures|option|forex|crypto|unknown",
  "timeframe": "",
  "direction": "long_only|short_only|long_short|unknown",
  "entry_logic": [],
  "exit_logic": {},
  "risk_constraints": {},
  "session_filter": {},
  "backtest_requirement": {},
  "deployment_target": "draft|paper|live",
  "assumptions": [],
  "missing_fields": [],
  "rejected": false,
  "rejection_reason": null
}
```

---

## 11.2 Preset YAML Generator Prompt

目标：

> 根据 StrategyIntent 和 Strategy Studio Preset Schema 生成 YAML。

这个 prompt 必须包含完整规则。

示例：

```text
你是 Strategy Studio Preset YAML 生成器。

你将收到：
1. StrategyIntent JSON
2. Strategy Studio Preset Schema
3. 可用节点类型列表
4. 参数模板规则
5. 输出 YAML 示例

你的任务：
根据 StrategyIntent 生成一个合法的 preset YAML。

硬性规则：
1. 只输出 YAML，不要输出 markdown 代码块。
2. YAML 顶层必须是 preset。
3. preset.id 必须使用 kebab 或 snake case，不允许空格。
4. preset.lifecycle.status 必须是 draft。
5. preset.lifecycle.requires_review 必须是 true。
6. 生成的 preset 不能直接启用 live。
7. workflow.nodes 必须包含唯一 id。
8. workflow.edges 中引用的节点必须存在。
9. 所有用户可调参数必须放在 parameters 中。
10. 节点 config 中引用参数时，使用 {{ parameters.xxx }}。
11. 如果用户没有说明指标周期，可以使用默认值，但必须写入 notes.assumptions。
12. 不允许生成 order.place、broker.execute、live.deploy 类型节点。
13. 输出必须能被 YAML parser 解析。
```

同时在 prompt 中嵌入：

```yaml
Allowed node types:
  - data.bars
  - indicator.adx
  - indicator.atr
  - indicator.hma
  - indicator.slope
  - indicator.rsi
  - indicator.ema
  - filter.session
  - filter.volume
  - signal.condition
  - risk.intraday
  - output.trade_signal
```

这样 AI 才不会发明不存在的节点。

---

## 11.3 YAML Repair Prompt

目标：

> 当 Studio validate 返回错误时，让 AI 修复 YAML。

输入：

```json
{
  "yaml": "...",
  "validation_errors": [
    {
      "path": "workflow.nodes[3].type",
      "message": "Unknown node type indicator.hma_slope"
    }
  ],
  "allowed_node_types": [...]
}
```

Prompt：

```text
你是 Strategy Studio Preset YAML 修复器。

你将收到一个 YAML 和校验错误。
你的任务是修复 YAML，使其符合 schema。

规则：
1. 只输出修复后的 YAML。
2. 不改变用户原始策略意图，除非必须修复非法结构。
3. 不新增未允许的节点类型。
4. 如果某个节点类型不存在，请使用 allowed_node_types 中最接近的合法节点组合替代。
5. 不输出解释。
```

这个非常关键。
实际开发中，AI 第一次生成的 YAML 经常会有小错误。你需要一个自动 repair loop。

推荐限制：

```text
最多自动修复 2 次。
超过 2 次仍失败，则把错误显示给用户。
```

---

## 11.4 Studio Action Planner Prompt

目标：

> 判断下一步应该调用哪个 Studio 接口。

不过第一版可以不用 LLM 判断，直接用状态机做。

推荐第一版用代码控制：

```text
preset_generated
  → validate_preset
  → import_preset
  → create_workflow
  → run_workflow
  → bind_strategy
```

除非用户中途说：

> “不要运行，先只导入 preset。”

这时才让 LLM 判断用户意图。

---

## 11.5 Result Explainer Prompt

目标：

> 把 Studio 接口返回的结果解释给用户。

比如 workflow run 返回一堆指标，Agent 应该说：

```text
这次回测总共 64 笔，胜率 48%，profit factor 1.32，最大回撤 7.2%。整体是轻微正期望，但优势不强。主要问题是交易次数偏多，建议下一版加入 ATR 最小波动过滤，或者缩短交易窗口。
```

但它不能说：

```text
这个策略肯定赚钱。
```

---

# 12. Preset Schema 要先设计好

这是整个系统的根。

你不能只靠 prompt 约束 AI。
应该有一个机器可校验的 schema。

建议你定义：

```text
preset.schema.json
```

然后 Strategy Studio 的 `/presets/validate` 使用这个 schema 校验。

---

## 12.1 推荐 Preset 顶层结构

```yaml
preset:
  id: string
  name: string
  version: string
  description: string

  tags: []

  lifecycle:
    status: draft
    generated_by: string
    requires_review: true
    default_target: paper

  parameters: {}

  workflow:
    nodes: []
    edges: []

  notes:
    assumptions: []
    limitations: []
```

---

## 12.2 节点结构

```yaml
- id: string
  type: string
  name: string
  inputs: {}
  config: {}
```

---

## 12.3 边结构

```yaml
- from: node_id
  to: node_id
```

如果你的节点 input 更复杂，也可以这样：

```yaml
- from: adx.output
  to: signal.inputs.adx
```

我更建议边写成精确端口形式：

```yaml
edges:
  - from: market_data.output
    to: adx.bars
  - from: adx.output
    to: signal.adx
```

因为以后节点多了，只写 node id 容易歧义。

---

# 13. 更推荐的边结构

建议用这种：

```yaml
edges:
  - id: e_market_data_to_adx
    from:
      node: market_data
      port: output
    to:
      node: adx
      port: bars
```

虽然 YAML 长一点，但更稳定，适合 schema 校验，也适合前端 DAG 渲染。

---

# 14. Agent 生成 YAML 的可靠性设计

为了让 AI 稳定生成合法 preset，你需要 6 层约束。

---

## 14.1 Prompt 约束

告诉 AI 能生成什么、不能生成什么。

---

## 14.2 Schema 约束

后端用 JSON Schema / Pydantic 严格校验。

---

## 14.3 Allowed Node Types

不要让 AI 自由发明节点。

应该由 Strategy Studio 提供：

```http
GET /api/studio/node-types
```

返回：

```json
{
  "node_types": [
    {
      "type": "data.bars",
      "inputs": {},
      "outputs": {
        "output": "BarSeries"
      },
      "config_schema": {}
    },
    {
      "type": "indicator.adx",
      "inputs": {
        "bars": "BarSeries"
      },
      "outputs": {
        "output": "IndicatorSeries"
      },
      "config_schema": {
        "period": "integer"
      }
    }
  ]
}
```

Agent 在生成 YAML 前，先请求这个接口，然后把可用节点列表塞给 LLM。

---

## 14.4 Example Few-shot

Prompt 里必须提供 2–5 个高质量示例：

1. MNQ ADX + HMA 趋势策略
2. QQQ RSI 均值回归策略
3. SPY EMA crossover 策略
4. 新闻过滤策略，后续再加
5. 只生成 screener 不交易的 workflow

这些示例能显著提高 YAML 质量。

---

## 14.5 Repair Loop

流程：

```text
LLM 生成 YAML
  ↓
Studio validate
  ↓
如果失败，把错误发给 YAML Repair Prompt
  ↓
再 validate
  ↓
最多 2 次
```

---

## 14.6 Human Preview

导入前必须让用户预览：

* 策略名称
* symbol
* timeframe
* 入场条件
* 出场条件
* 风控
* YAML
* 假设项
* 警告

---

# 15. Agent Service 的内部模块设计

建议目录结构：

```text
agent-service/
  app/
    main.py

    api/
      chat.py
      sessions.py
      actions.py
      static.py

    agents/
      base.py
      registry.py

      strategy_studio/
        agent.py
        state_machine.py
        prompts.py
        schemas.py
        yaml_generator.py
        yaml_repair.py
        studio_client.py
        actions.py

    llm/
      base.py
      openai_provider.py
      anthropic_provider.py
      ollama_provider.py
      openai_compatible_provider.py

    storage/
      session_store.py
      sqlite_store.py

    config.py

  static/
    agent-widget.js
    agent-chat.html
    agent-chat.css

  prompts/
    strategy_studio/
      intent_parser.md
      preset_yaml_generator.md
      yaml_repair.md
      result_explainer.md
```

第一版可以用 SQLite 存 session。
如果你系统已有 MariaDB，也可以直接用 MariaDB。

---

# 16. Agent Session 数据结构

```json
{
  "session_id": "agent_sess_001",
  "agent_type": "strategy_studio",
  "state": "awaiting_user_confirmation",
  "messages": [
    {
      "role": "user",
      "content": "我想做 MNQ 5m 趋势策略..."
    },
    {
      "role": "assistant",
      "content": "我已经生成了 preset 草案..."
    }
  ],
  "artifacts": [
    {
      "artifact_id": "artifact_preset_yaml_001",
      "type": "preset_yaml",
      "content": "preset:\n  id: ..."
    }
  ],
  "studio_refs": {
    "preset_id": null,
    "workflow_id": null,
    "run_id": null,
    "strategy_id": null,
    "deployment_id": null
  },
  "created_at": "2026-04-25T10:00:00Z",
  "updated_at": "2026-04-25T10:05:00Z"
}
```

---

# 17. Studio API 需要补齐哪些接口？

如果 Strategy Studio 现在还没有这些接口，我建议优先补齐：

## Preset 相关

```text
GET  /api/studio/node-types
POST /api/studio/presets/validate
POST /api/studio/presets/import
GET  /api/studio/presets
GET  /api/studio/presets/{preset_id}
```

## Workflow 相关

```text
POST /api/studio/workflows/from-preset
GET  /api/studio/workflows/{workflow_id}
POST /api/studio/workflows/{workflow_id}/run
GET  /api/studio/workflow-runs/{run_id}
```

## Strategy 相关

```text
POST /api/studio/strategies/bind-workflow
GET  /api/studio/strategies/{strategy_id}
```

## Deployment 相关

```text
POST /api/studio/deployments
GET  /api/studio/deployments/{deployment_id}
POST /api/studio/deployments/{deployment_id}/confirm
```

第一版可以先不做 live deployment，只支持 paper。

---

# 18. Agent 的动作按钮设计

Agent 不应该只“聊天”，而应该每一步提供明确动作。

例如生成 preset 后：

```json
[
  {
    "id": "preview_yaml",
    "label": "预览 YAML"
  },
  {
    "id": "validate_preset",
    "label": "校验 Preset"
  },
  {
    "id": "import_preset",
    "label": "导入 Preset",
    "requires_confirmation": true
  }
]
```

导入 preset 后：

```json
[
  {
    "id": "create_workflow_from_preset",
    "label": "生成 Workflow",
    "requires_confirmation": true
  }
]
```

workflow 创建后：

```json
[
  {
    "id": "run_workflow_backtest",
    "label": "运行回测",
    "requires_confirmation": true
  },
  {
    "id": "open_workflow_in_studio",
    "label": "在 Studio 中打开"
  }
]
```

回测完成后：

```json
[
  {
    "id": "bind_as_paper_strategy",
    "label": "绑定为 Paper 策略",
    "requires_confirmation": true
  },
  {
    "id": "generate_v2_preset",
    "label": "根据结果生成 v2"
  }
]
```

---

# 19. 第一版不要做太多“智能自动执行”

我建议第一版流程是半自动：

```text
Agent 生成 preset
用户确认
Agent 导入 preset
用户确认
Agent 生成 workflow
用户确认
Agent 运行 workflow
用户确认
Agent 绑定 paper strategy
```

不要一条消息就自动做完全部流程。

因为策略生成涉及风险，用户应该看到中间结果。

后续可以加：

```text
一键完成 research flow
```

但默认还是分步。

---

# 20. 关于“以后继续开发新的 agent”的扩展性

你的独立 agent-service 方案天然适合扩展。

关键是做一个 Agent Registry。

```python
class BaseAgent:
    agent_type: str

    async def handle_message(self, session, message):
        raise NotImplementedError

    async def handle_action(self, session, action_id, arguments):
        raise NotImplementedError
```

注册：

```python
AGENT_REGISTRY = {
    "strategy_studio": StrategyStudioAgent(),
    "ops": OpsAgent(),
    "news": NewsAgent(),
    "audit": AuditAgent()
}
```

前端传：

```json
{
  "agent_type": "strategy_studio"
}
```

以后新增 agent 不需要改 widget，只需要后端多一个 agent type。

---

# 21. 不同 Agent 复用的公共能力

| 公共能力          | Strategy Agent | Ops Agent | News Agent | Audit Agent |
| ------------- | -------------: | --------: | ---------: | ----------: |
| 对话 session    |             复用 |        复用 |         复用 |          复用 |
| LLM provider  |             复用 |        复用 |         复用 |          复用 |
| prompt 管理     |             复用 |        复用 |         复用 |          复用 |
| artifact 管理   |             复用 |        复用 |         复用 |          复用 |
| action button |             复用 |        复用 |         复用 |          复用 |
| 外部 API client |           各自实现 |      各自实现 |       各自实现 |        各自实现 |

---

# 22. 最小可行版本 MVP

我建议 MVP 控制在这几个功能：

## 后端

1. `agent-service` 独立服务。
2. 提供 `agent-widget.js`。
3. 提供 `/agent/strategy-studio` 独立页面。
4. 支持创建 session。
5. 支持聊天。
6. 支持调用 OpenAI-compatible LLM。
7. 支持自然语言 → StrategyIntent JSON。
8. 支持 StrategyIntent → preset YAML。
9. 支持调用 Studio `/presets/validate`。
10. 支持调用 Studio `/presets/import`。
11. 支持基于 preset 创建 workflow。
12. 支持返回 action buttons。

## 前端

1. 右下角浮动图标。
2. 聊天窗口。
3. YAML 预览。
4. 操作按钮。
5. 状态显示。
6. 可跳转打开 Studio workflow 页面。

## Strategy Studio

1. preset schema。
2. preset validate。
3. preset import。
4. from preset create workflow。

第一版可以先不做：

* 自动运行 workflow
* 自动绑定 strategy
* 自动部署
* 多 Agent
* 复杂记忆
* OpenClaw skill
* 云端订阅验证

---

# 23. 推荐开发顺序

## 第一步：定义 Preset Schema

这是最重要的。

没有 schema，prompt 没有边界，AI 生成质量不可控。

---

## 第二步：实现 Studio preset validate/import

先不用 Agent，手工导入 YAML 能成功。

---

## 第三步：实现 Agent Service 最小聊天接口

让用户输入一句话，返回 preset YAML。

---

## 第四步：加入 validate + repair loop

这是提高成功率的关键。

---

## 第五步：加入 import preset 动作

Agent 可以真正把 YAML 导入 Studio。

---

## 第六步：加入 create workflow from preset

实现从策略想法到可运行 workflow 的闭环。

---

## 第七步：加入 run workflow / bind paper strategy

这时才进入真正策略研究流程。

---

# 24. 你的方案里最需要注意的风险

## 风险 1：AI 发明不存在的节点

解决：

* Studio 提供 node types 接口。
* Prompt 中只允许使用 node types 列表。
* Schema 校验。
* Repair loop。

---

## 风险 2：YAML 看起来对，但语义错

例如：

```yaml
ADX > 40
```

被生成成：

```yaml
ADX < 40
```

解决：

* 先生成 StrategyIntent JSON。
* YAML 生成后，再让 Agent 做一次 semantic check：

```text
用户需求 vs YAML 摘要是否一致？
```

---

## 风险 3：Preset 导入后用户找不到

解决：

* Agent 导入后返回 Studio 链接。
* Preset 加 `generated-by-agent` tag。
* Preset 列表支持按来源过滤。

---

## 风险 4：版本混乱

解决：

Preset ID 自动加版本：

```text
mnq_adx_hma_long_trend_v1
mnq_adx_hma_long_trend_v2
mnq_adx_hma_long_trend_v3
```

并记录来源：

```yaml
lineage:
  parent_preset_id: mnq_adx_hma_long_trend_v1
  change_reason: "Added ATR volatility filter after weak backtest result."
```

---

## 风险 5：Agent 被用户诱导生成危险策略

例如：

> “帮我生成一个无限加仓、亏了就翻倍的策略。”

解决：

* Prompt 禁止。
* Schema 限制。
* Strategy Studio validate 拒绝。
* risk preset policy 拒绝。

---

# 25. 最终推荐方案

你的方向可以确定为：

```text
agent-service 独立部署
  ↓
提供轻量聊天 UI 和嵌入式 JS widget
  ↓
用户自然语言输入策略需求
  ↓
Agent 生成 StrategyIntent JSON
  ↓
Agent 生成 Preset YAML
  ↓
调用 Strategy Studio validate
  ↓
自动 repair，最多 2 次
  ↓
用户确认
  ↓
导入 preset
  ↓
基于 preset 生成 workflow
  ↓
后续调用 Studio 接口运行、绑定、部署
```

这条路线非常适合 MVP。

一句话总结：

**你不需要一开始做一个“万能 Agent 系统”，而是应该先做一个独立的、轻量的、专门服务 Strategy Studio 的 Preset 生成与流程编排 Agent。它通过 JS widget 嵌入前端，通过 LLM 生成 YAML，通过 Studio API 完成后续动作。**

这个方案边界清楚、工程复杂度可控、风险低，而且非常适合后续商业化。
