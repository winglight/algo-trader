# Agents Service 基于当前代码的完整设计与实施方案

## 1. 背景与目标

`docs/agents_service/architecture_design.md` 中提出的方向是可行的：先把 Agents Service 定位为“系统统一 AI/Agent 入口”，第一阶段只让它服务 Strategy Studio 的 workflow/preset 生成、校验、导入、运行与绑定。结合当前代码状态，需要修正几个前提：

- Agents Service 不再负责提供后端静态聊天页面；它必须有独立前端页面，由现有前端工程维护。
- 当前 Strategy Studio 的示例 preset 仍写死在 `frontend/src/pages/StrategyStudioPage.tsx` 的 `buildDemoWorkflowDefinition()` 中，不利于 agent 读取、复用、版本管理和 CRUD。旧 `workflow templates` 与目标 preset 资产重叠，迁移后不再保留双轨模板体系。
- 当前 LLM 代码在 `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py`，主程序通过 `/llm/*` 代理到 strategy service；迁移后应由 Agents Service 统一提供 LLM HTTP API，其他服务不能继续直接代码调用 `ati_shared_sdk.llm`。
- Agents Service 必须和其他服务一致：独立端口、独立 env、日志目录、docker compose 服务、数据持久化、audit 事件、健康检查、OpenAPI、前端页面和说明文档。

第一阶段目标：

1. 新增独立 `agents` 服务，提供 agent registry、chat session、LLM provider、prompt template、agent action、执行进度与审计。
2. 将 Strategy Studio preset 从前端硬编码迁移为可维护数据，并提供 CRUD/validate/install/from-preset 接口。
3. 提供 Strategy Studio Agent：自然语言策略需求 -> `StrategyIntent JSON` -> `Preset YAML` -> Strategy Studio workflow。
4. 以兼容方式迁移 LLM：保留原 API 调用路径一段时间，但实现上改为 HTTP 调用 Agents Service。

## 2. 当前代码基线

### 2.1 Strategy Studio 现状

当前服务入口：

- 后端服务：`cloud/backend/src/strategy_studio_service`
- API：`cloud/backend/src/strategy_studio_service/api.py`
- 当前主要接口：
  - `GET /strategy-studio/node-registry`
  - `GET /strategy-studio/workflows`
  - `POST /strategy-studio/workflows`
  - `PUT /strategy-studio/workflows/{workflow_id}`
  - `POST /strategy-studio/workflows/{workflow_id}/validate`
  - `POST /strategy-studio/workflows/{workflow_id}/run`
  - `POST /strategy-studio/workflows/{workflow_id}/run-async`
  - `GET /strategy-studio/templates`
  - `GET /strategy-studio/templates/{template_id}`
  - `POST /strategy-studio/templates/{template_id}/install`
  - `POST /strategy-studio/spec/validate`
  - `POST /strategy-studio/spec/deploy`
  - `POST /strategy-studio/strategies/draft`

现有 `templates` 更接近 workflow template，不等于 agent 需要生成的 preset。它保存的是 `StrategyStudioWorkflowTemplate`，核心字段是 `workflowJson` 和 `parameterSchema`。这块功能会被 preset 完全替代。

旧 workflow templates 删除范围：

- 删除 `StrategyStudioWorkflowTemplate*` schemas、store、repository、service 方法和 API。
- 删除 `GET /strategy-studio/templates`、`GET /strategy-studio/templates/{template_id}`、`POST /strategy-studio/templates/{template_id}/install`。
- 删除 `STRATEGY_STUDIO_TEMPLATE_PATH` 初始化链路或标记为废弃，不再写 `data/strategy_studio/templates.json`。
- 前端删除 workflow template service/type；原 Strategy Studio “Templates” tab 如果还保留，只用于 LLM prompt templates 或改名为 “Prompts”，避免和 preset 混淆。
- 新增 preset API 后，所有“生成示例工作流/安装模板”的入口都改为 `POST /strategy-studio/workflows/from-preset`。

### 2.2 前端 preset 硬编码现状

当前前端示例 workflow 由 `frontend/src/pages/StrategyStudioPage.tsx` 的 `buildDemoWorkflowDefinition()` 生成，包含：

- `trend_coded`
- `news_regime`
- `options_key_level_retest`
- 默认 guardrailed signal

这些内容目前不可由后端管理，也没有版本、schema、审计、导入校验或 API CRUD。Agent 无法可靠引用这些 preset，只能复制前端逻辑，这是第一阶段必须先改的点。迁移完成后，Strategy Studio 前端不得再包含业务 preset 定义，只能调用 preset API。

### 2.3 LLM 现状

当前 LLM 能力集中在 `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py`：

- `LlmProviderConfig`
- `LlmPromptTemplate`
- `LlmPromptTemplateStore`
- `LlmService`
- `default_prompt_templates()`
- `render_prompt()`
- `resolve_llm_prompt_templates_path()`
- `resolve_llm_log_path()`

当前主程序路由在 `src/server/routes/llm.py`，实际多处仍以 strategy service 为 LLM 执行方。迁移目标不是把代码复制一份给 Agents Service 后继续被其他服务 import，而是让 Agents Service 成为唯一 LLM HTTP Provider。

## 3. 目标架构

```text
frontend
  ├── /agents
  │   ├── Agents 列表与配置
  │   ├── Chat 工作台
  │   ├── LLM Providers
  │   ├── Prompt Templates
  │   └── Agent Runs / Audit
  └── /strategy-studio
      └── 使用后端 preset 数据，不再硬编码 demo workflow

api gateway / server
  ├── /agents/*  -> agents service
  ├── /llm/*     -> 兼容代理到 agents service
  └── /strategy-studio/* -> strategy-studio service

agents service
  ├── agent registry
  ├── chat sessions
  ├── action/run progress
  ├── LLM providers
  ├── prompt templates
  ├── Strategy Studio Agent
  └── Strategy Studio API client

strategy-studio service
  ├── workflow CRUD/run/validate/deploy
  ├── node registry
  ├── StrategySpec validate/deploy
  └── preset CRUD/validate/install/from-preset
```

职责边界：

- Agents Service 可以调用 Strategy Studio API。
- Agents Service 第一阶段不得直接调用 orders、risk、market-data、account 等交易底层服务。
- Agents Service 负责自然语言理解、LLM provider、prompt、chat session、agent action orchestration。
- Strategy Studio 负责 workflow/preset/spec 的结构化校验和持久化。

## 4. Strategy Studio Preset 数据化改造

### 4.1 新增数据目录与文件

建议新增：

```text
data/strategy_studio/presets/
  trend_coded.v1.yaml
  news_regime.v1.yaml
  guardrailed_signal.v1.yaml
  options_key_level_retest.v1.yaml

docs/strategy_studio/presets/
  preset_schema.md
  preset_authoring_guide.md
  ai_preset_generation_guide.md
```

`data/strategy_studio/presets/*.yaml` 是系统内置 preset 源文件；数据库/配置表保存用户创建和 agent 生成的 preset。内置文件在服务启动时 seed，不由前端硬编码。

### 4.2 Preset YAML 格式

顶层必须是 `preset`：

```yaml
preset:
  id: options_key_level_retest
  version: 1.0.0
  name: Options Key Level Retest
  category: signal
  description: SPY/QQQ/IWM key-level options workflow.
  lifecycle:
    status: draft
    requires_review: true
    source: system
  tags:
    - options
    - key-levels
    - strategy-studio
  parameters:
    fields:
      - name: symbol
        label: Underlying
        component: select
        default: SPY
        options: [SPY, QQQ, IWM]
      - name: timeframe
        label: Timeframe
        component: select
        default: 2m
        options: [1m, 2m, 5m, 15m]
  workflow:
    executionProfile:
      mode: paper
      symbol: "{{symbol}}"
      timeframe: "{{timeframe}}"
      duration: 5d
      timezone: America/New_York
      maxConcurrency: 1
      subscriptionTargets: []
    outputContract:
      type: trade_signal_batch
      publishable: true
    nodes: []
    edges: []
    outputNodeId: trade-signal-batch
    settings: {}
    metadata: {}
```

开发约束：

- `preset.id` 使用 `snake_case` 或 `kebab-case`，禁止空格。
- `preset.lifecycle.status` 初始必须是 `draft`。
- agent 生成的 preset 必须 `requires_review: true`。
- preset 不得直接生成 live deployment，只能生成 draft/paper workflow。
- `workflow.nodes[].type` 必须来自 `GET /strategy-studio/node-registry`。
- `workflow.edges[].fromPath` 必须显式声明，不允许依赖隐式默认。
- `executionProfile.subscriptionTargets` 必须和 workflow source 节点一致。
- Coded Signal 必须使用 Strategy Studio 沙箱支持的 Python 子集，不允许 import、文件 IO、网络 IO。

### 4.3 后端模型

新增 `StrategyStudioPreset`：

```python
class StrategyStudioPreset(BaseModel):
    preset_id: str
    version: str
    name: str
    category: str
    description: str | None
    lifecycle: dict[str, Any]
    tags: list[str]
    parameters: dict[str, Any]
    workflow: StrategyStudioWorkflowDefinition
    created_by: str | None
    updated_at: str | None
```

新增 store/repository：

- `StrategyStudioPresetStore`
- `StrategyStudioPresetRepository`
- 文件路径：`STRATEGY_STUDIO_PRESET_PATH=data/strategy_studio/presets.json`
- DB 表：`studio_workflow_presets`

建议表结构：

```sql
CREATE TABLE IF NOT EXISTS studio_workflow_presets (
    preset_id VARCHAR(191) NOT NULL,
    version VARCHAR(64) NOT NULL,
    name VARCHAR(255) NOT NULL,
    category VARCHAR(64) NULL,
    description TEXT NULL,
    preset_yaml LONGTEXT NOT NULL,
    preset_json JSON NULL,
    source VARCHAR(64) NULL,
    created_by VARCHAR(191) NULL,
    tags_json JSON NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'draft',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (preset_id, version)
);
```

### 4.4 Preset CRUD API

在 Strategy Studio service 增加：

```text
GET    /strategy-studio/presets
GET    /strategy-studio/presets/{preset_id}
POST   /strategy-studio/presets/validate
POST   /strategy-studio/presets/import
PUT    /strategy-studio/presets/{preset_id}
DELETE /strategy-studio/presets/{preset_id}
POST   /strategy-studio/presets/{preset_id}/install
POST   /strategy-studio/workflows/from-preset
```

`POST /strategy-studio/presets/validate`：

```json
{
  "contentType": "yaml",
  "content": "preset:\n  id: ..."
}
```

返回：

```json
{
  "ok": true,
  "presetId": "options_key_level_retest",
  "issues": [],
  "normalizedPreset": {}
}
```

`POST /strategy-studio/presets/import`：

```json
{
  "contentType": "yaml",
  "content": "preset:\n  id: ...",
  "conflictPolicy": "reject"
}
```

`POST /strategy-studio/workflows/from-preset`：

```json
{
  "presetId": "options_key_level_retest",
  "version": "1.0.0",
  "parameters": {
    "symbol": "SPY",
    "timeframe": "2m"
  },
  "contextId": "strategy-studio-default"
}
```

返回新建 workflow，并可选更新 workflow context selected workflow。

### 4.5 前端改造

`StrategyStudioPage.tsx` 需要移除 `buildDemoWorkflowDefinition()` 中的硬编码 preset 分支。替代方式：

1. 页面加载时调用 `GET /strategy-studio/presets`。
2. “生成示例工作流”按钮改为选择 preset。
3. 点击后调用 `POST /strategy-studio/workflows/from-preset`。
4. Preset 管理页展示 YAML、参数 schema、版本、来源、最近更新时间、安装次数。

保留 `makeDagNode()` 这类 UI helper 可以，但不得再承载 preset 业务定义。

## 5. Agents Service 后端设计

### 5.1 目录结构

```text
cloud/backend/src/agents_service/
  __init__.py
  application.py
  api.py
  config.py
  schemas.py
  repository.py
  service.py
  audit.py
  llm/
    providers.py
    prompts.py
    service.py
    templates.py
  agents/
    registry.py
    base.py
    strategy_studio_agent.py
  clients/
    strategy_studio.py
  prompts/
    strategy_intent_generator.md
    preset_yaml_generator.md
    preset_yaml_repair.md
    workflow_action_planner.md
```

### 5.2 服务配置

新增：

```text
config/agents_service.env.example
config/agents_service.env
scripts/env/generate_agents_env.py
```

关键环境变量：

```text
AGENTS_SERVICE_HOST=0.0.0.0
AGENTS_SERVICE_PORT=8113
AGENTS_SERVICE_NAME=agents
AGENTS_DATA_PATH=data/agents_service
AGENTS_LOG_DIR=logs/agents_service
AGENTS_AUDIT_ENABLED=true
AGENTS_DEFAULT_AGENT=strategy_studio_agent
AGENTS_STRATEGY_STUDIO_URL=http://strategy-studio-service:8112
AGENTS_LLM_PROVIDER_CONFIG_PATH=data/agents_service/llm_providers.json
AGENTS_PROMPT_TEMPLATES_PATH=data/agents_service/prompt_templates.json
AGENTS_CHAT_SESSION_PATH=data/agents_service/chat_sessions.json
AGENTS_ACTION_RUN_PATH=data/agents_service/action_runs.json
```

Docker：

- docker compose 服务名：`agents-service`
- 容器名：`algo-trader-agents`
- 宿主端口：`8113`
- 服务发现名：`agents`
- 健康检查：`GET /healthz`、`GET /readyz`

后台脚本：

- `./scripts/run/backend.sh agents`
- `./scripts/run/backend.sh restart agents`

### 5.3 数据模型

Agent registry：

```json
{
  "agentId": "strategy_studio_agent",
  "name": "Strategy Studio Agent",
  "description": "Generate and operate Strategy Studio presets/workflows.",
  "status": "enabled",
  "capabilities": [
    "strategy_intent.generate",
    "preset_yaml.generate",
    "preset.validate",
    "preset.import",
    "workflow.from_preset",
    "workflow.run",
    "strategy.bind_draft"
  ],
  "examples": [
    "帮我创建一个 MNQ 5m 趋势 preset，只做多，ADX>30，最多每天 3 笔。",
    "基于 SPY 2m 的关键位回踩生成一个 0DTE 期权 workflow。"
  ]
}
```

Chat session：

```json
{
  "sessionId": "agent-session-...",
  "agentId": "strategy_studio_agent",
  "title": "Create SPY options workflow",
  "messages": [],
  "state": "awaiting_user_confirmation",
  "artifacts": [],
  "createdAt": "...",
  "updatedAt": "..."
}
```

Agent action run：

```json
{
  "runId": "agent-run-...",
  "sessionId": "agent-session-...",
  "agentId": "strategy_studio_agent",
  "status": "running",
  "steps": [
    {"id": "parse_intent", "status": "completed"},
    {"id": "generate_preset_yaml", "status": "running"},
    {"id": "validate_preset", "status": "pending"}
  ],
  "progress": 45,
  "createdAt": "...",
  "updatedAt": "..."
}
```

LLM provider：

```json
{
  "providerId": "openai-default",
  "provider": "openai",
  "baseUrl": "https://api.openai.com/v1",
  "model": "gpt-4.1-mini",
  "apiKeyRef": "OPENAI_API_KEY",
  "enabled": true,
  "timeoutSeconds": 60
}
```

Provider 类型需要覆盖主流服务，同时保持现有“一个 HTTP endpoint + model + token + stream”的 AI 服务模式：

- `openai`：OpenAI 官方 Chat Completions / Responses 兼容层。
- `azure_openai`：Azure OpenAI deployment endpoint。
- `anthropic`：Claude Messages API。
- `google_gemini`：Gemini GenerateContent API。
- `openai_compatible`：vLLM、LiteLLM、OpenRouter、Together、Fireworks、DeepSeek、Moonshot、Qwen compatible endpoint。
- `ollama`：本地 Ollama `/api/chat`。
- `local_http`：保留当前系统已有的自定义 AI 服务模式。

所有 provider 在 Agents Service 内归一为同一个 `POST /agents/llm/chat` 和 `POST /agents/llm/templates/run` 响应结构。其他服务只看统一接口，不感知 provider 差异。

### 5.4 API

Agents：

```text
GET  /healthz
GET  /readyz
GET  /agents
GET  /agents/{agent_id}
PUT  /agents/{agent_id}/config
GET  /agents/{agent_id}/examples
```

Chat：

```text
POST /agents/chat/sessions
GET  /agents/chat/sessions
GET  /agents/chat/sessions/{session_id}
POST /agents/chat/sessions/{session_id}/messages
POST /agents/chat/sessions/{session_id}/actions/{action_id}
GET  /agents/runs/{run_id}
GET  /agents/runs/{run_id}/events
```

LLM：

```text
GET  /agents/llm/providers
POST /agents/llm/providers
PUT  /agents/llm/providers/{provider_id}
DELETE /agents/llm/providers/{provider_id}
POST /agents/llm/chat
POST /agents/llm/templates/run
GET  /agents/llm/prompt-templates
POST /agents/llm/prompt-templates
PUT  /agents/llm/prompt-templates/{template_id}
DELETE /agents/llm/prompt-templates/{template_id}
```

Strategy Studio Agent internal tools：

```text
POST /agents/strategy-studio/intent
POST /agents/strategy-studio/preset-yaml
POST /agents/strategy-studio/preset-yaml/repair
POST /agents/strategy-studio/workflow-plan
```

这些 internal tools 可以先只给前端和 agent service 自身使用，不作为公开交易 API。

## 6. LLM 功能迁移方案

### 6.1 迁移原则

- `packages/ati-shared-sdk/src/ati_shared_sdk/llm` 迁入 `cloud/backend/src/agents_service/llm` 或保留为纯 schema/compat 包，但业务执行只能在 Agents Service。
- 其他服务不得再直接 import `LlmService` 执行请求。
- 主程序 `/llm/*` 保留兼容入口，但代理目标改为 `AGENTS_SERVICE_URL`。
- strategy service 中依赖 LLM 的功能改为通过 HTTP 调用 `/agents/llm/templates/run`。
- LLM 请求日志写入 `logs/agents_service/llm_requests.log`，不再写主程序或 strategy service 日志。

### 6.2 兼容层

保留现有主程序接口：

```text
GET  /llm/templates
PUT  /llm/templates
POST /llm/run
```

实现调整：

- `src/server/routes/llm.py` 不再代理 strategy service。
- 新增 `src/server/agents.py` client。
- 所有 `/llm/*` 请求转发到 Agents Service。
- 返回结构保持现有字段，新增字段仅作为可选字段。

### 6.3 Provider 适配

OpenAI：

- endpoint：`POST {baseUrl}/chat/completions` 或 Responses API，第一版建议先兼容 chat completions。
- 支持 `model`、`temperature`、`maxTokens`、`stream`。

OpenAI-compatible：

- 用同一协议适配 vLLM、LiteLLM、第三方网关。

Ollama：

- endpoint：`POST /api/chat`
- 模型名来自 provider config。

所有 provider 输出统一为：

```json
{
  "requestId": "llm-...",
  "providerId": "openai-default",
  "model": "gpt-4.1-mini",
  "content": "...",
  "json": {},
  "usage": {},
  "latencyMs": 1234
}
```

## 7. Strategy Studio Agent 设计

### 7.1 Agent 工作流

```text
user message
  -> parse StrategyIntent JSON
  -> ask clarification when required fields are missing
  -> generate Preset YAML
  -> validate Preset YAML through Strategy Studio API
  -> return YAML preview + validation result
  -> wait user confirmation
  -> import preset
  -> create workflow from preset
  -> validate workflow
  -> optional run workflow
  -> optional build strategy draft / bind
```

每个会改变 Strategy Studio 状态的动作必须用户确认：

- import preset
- overwrite preset
- create workflow
- run workflow
- bind workflow to strategy
- deploy StrategySpec

### 7.2 StrategyIntent JSON

Agent 先生成中间结构，不直接生成 YAML：

```json
{
  "intent_type": "create_strategy_preset",
  "name": "MNQ ADX HMA Long Trend",
  "asset": {
    "symbol": "MNQ",
    "sec_type": "FUT",
    "timeframe": "5m",
    "duration": "10d",
    "timezone": "America/New_York"
  },
  "direction": "long_only",
  "entry_logic": [
    {"type": "indicator_condition", "indicator": "ADX", "operator": ">", "value": 30},
    {"type": "indicator_condition", "indicator": "HMA_SLOPE", "operator": ">", "value": 0}
  ],
  "risk": {
    "max_trades_per_day": 3,
    "stop_loss": {"type": "atr_multiple", "value": 1.5},
    "take_profit": {"type": "rr", "value": 2.0}
  },
  "session": {
    "market": "US",
    "entry_window": {"start": "09:30:00", "end": "11:30:00", "timezone": "America/New_York"}
  },
  "workflow_preferences": {
    "nodes": ["source.market_bars", "feature.indicator_pack", "decision.coded_signal", "risk.signal_guardrails", "execution.trade_signal_batch"],
    "mode": "paper"
  },
  "requires_review": true
}
```

### 7.3 Agent Prompt 模板

#### 7.3.1 StrategyIntent Generator

存放：`cloud/backend/src/agents_service/prompts/strategy_intent_generator.md`

```text
你是 Strategy Studio 的策略意图解析器。你的任务是把用户自然语言转换为 StrategyIntent JSON。

硬性规则：
1. 只输出 JSON，不输出 Markdown。
2. 不得编造用户没有提供的交易权限、账户、live 部署意图。
3. 缺失但必要的信息放入 missing_fields。
4. 如果用户要求期权策略，必须区分 underlying_symbol 与 execution_target。
5. 第一阶段只能生成 Strategy Studio workflow 相关意图。
6. 不允许输出直接下单、绕过 Strategy Studio、绕过风控的动作。

用户输入：
{{user_message}}

输出 JSON schema：
{{strategy_intent_schema}}

附件要求：
实际请求 LLM 时，不要把完整节点说明、StrategySpec 说明、demo intent JSON 直接嵌入 prompt。必须以 attachments 形式提供：
- `node_registry.json`
- `strategy_spec_summary.json`
- `strategy_intent_schema.json`
- `demo_strategy_intents.json`
```

#### 7.3.2 Preset YAML Generator

存放：`cloud/backend/src/agents_service/prompts/preset_yaml_generator.md`

```text
你是 Strategy Studio Preset YAML 生成器。根据 StrategyIntent JSON 生成合法 preset YAML。

硬性规则：
1. 只输出 YAML，不输出 Markdown 代码块。
2. YAML 顶层必须是 preset。
3. preset.lifecycle.status 必须是 draft。
4. preset.lifecycle.requires_review 必须是 true。
5. workflow.outputContract.type 必须是 trade_signal_batch，除非 StrategyIntent 明确要求非交易分析。
6. workflow.nodes[].type 只能使用 node_registry 中存在的节点。
7. workflow.edges 必须完整连接所有非独立 source 节点。
8. source.market_bars 到 feature.indicator_pack 的 bars 输入必须使用 fromPath: $.data.rows。
9. 期权策略必须包含 source.option_chain，并在 coded signal 输出 contract。
10. 不得设置 live deployment。

StrategyIntent JSON：
{{strategy_intent}}

附件要求：
实际请求 LLM 时，不要把完整 preset schema、节点说明、SPEC 说明、demo preset 直接嵌入 prompt。必须以 attachments 形式提供：
- `preset_schema.yaml`
- `node_registry.json`
- `strategy_spec_summary.json`
- `demo_presets.yaml`
- `coded_signal_sandbox.md`
```

#### 7.3.3 Preset YAML Repair

```text
你是 Strategy Studio Preset YAML 修复器。根据校验错误修复 YAML。

只输出修复后的 YAML。

原始 YAML：
{{preset_yaml}}

校验错误：
{{validation_issues}}

附件要求：
实际请求 LLM 时，以 attachments 提供 `preset_schema.yaml`、`node_registry.json`、`strategy_spec_summary.json`，不要直接拼进 prompt 正文。
```

#### 7.3.4 Workflow Action Planner

```text
你是 Strategy Studio Agent 的动作规划器。

根据当前 session state、用户消息、已有 artifacts 和可用 actions，输出下一步动作 JSON。

规则：
1. 状态改变动作必须 requires_confirmation=true。
2. 不允许直接 deploy live。
3. 如果用户只是询问状态，只调用 read-only actions。

当前 agents：
{{agent_list}}

当前 session：
{{session_state}}

可用 actions：
{{available_actions}}

用户消息：
{{user_message}}
```

## 8. Agents 独立前端页面

新增前端路由：

```text
/agents
/agents/:agentId
/agents/chat/:sessionId
/agents/llm/providers
/agents/prompts
/agents/runs
```

页面结构：

- 左侧导航：Agents、Chat、LLM Providers、Prompt Templates、Runs、Audit。
- Agents 列表：展示 agent 名称、状态、能力、示例、最近运行。
- Agent 详情：配置、工具权限、prompt 绑定、启用/禁用。
- Chat 工作台：
  - agent 选择器
  - 输入框
  - 当前 agent 能力说明
  - 示例 prompt 快捷按钮
  - artifacts 面板：StrategyIntent JSON、Preset YAML、Workflow preview
  - action confirmation 面板
  - run progress timeline
- LLM Provider 配置：
  - OpenAI / OpenAI-compatible / Ollama
  - base URL、model、api key ref、启用状态、测试连接
- Prompt Templates：
  - 模板列表、版本、编辑、预览变量、试运行
- Runs：
  - run 状态、步骤、耗时、错误、关联 session、关联 workflow/preset。

聊天框辅助功能：

- `/agents`：列出可用 agents。
- `/help`：展示当前 agent 用法。
- `/examples`：展示示例策略需求。
- `/status`：展示当前 run 状态。
- `/artifacts`：列出本 session 生成的 JSON/YAML/workflow。
- `/cancel`：取消运行中的 agent action。

## 9. Audit、日志与数据治理

Agents Service 必须写入结构化日志：

```text
logs/agents_service/agents_service.log
logs/agents_service/llm_requests.log
logs/agents_service/chat_sessions.log
```

关键日志字段：

- `correlation_id`
- `session_id`
- `run_id`
- `agent_id`
- `provider_id`
- `prompt_template_id`
- `strategy_studio_workflow_id`
- `preset_id`
- `action_id`

Audit 事件：

```text
agent.session.created
agent.message.received
agent.intent.generated
agent.preset.generated
agent.preset.validated
agent.preset.import.requested
agent.preset.import.confirmed
agent.workflow.created
agent.workflow.run.requested
agent.strategy.binding.requested
agent.llm.request.completed
agent.llm.request.failed
```

所有状态改变 action 都要落 audit，包含用户确认记录。

## 10. 与 StrategySpec / workflow 节点规范的对齐

Agent 不应在 prompt 中硬编码完整节点规则，而应在每次生成前读取：

- `GET /strategy-studio/node-registry`
- `GET /strategy-studio/spec/summary`
- `GET /strategy-studio/presets?source=system`

Prompt 中只嵌入摘要和 schema 片段，避免上下文过大。

第一阶段必须覆盖的节点：

- `source.market_bars`
- `source.market_quote`
- `source.option_chain`
- `source.account_positions`
- `content.news_fetch`
- `feature.indicator_pack`
- `analysis.market_regime`
- `decision.coded_signal`
- `decision.ee_signal_engine`
- `risk.signal_guardrails`
- `execution.trade_signal_batch`

如果 node registry 返回缺少节点，Agent 应停止生成并返回 blocked 状态，不得使用不存在节点。

## 11. 未来 Agent 与集成规划

### 11.1 后续 Agent

- `strategy_studio_agent`：第一阶段交付。
- `backtest_agent`：根据 workflow/spec 发起回测、解释结果、建议参数调整。
- `risk_agent`：解释风控拒单、生成风控规则变更草案。
- `orders_agent`：只读解释订单状态、成交、拒单原因；写操作需要强确认。
- `audit_agent`：聚合审计事件、定位链路问题。
- `news_agent`：解释新闻/情绪对策略的影响。
- `ops_agent`：服务健康、日志摘要、配置检查。

### 11.2 OpenClaw Skill 集成

OpenClaw Skill 这类外部 skill 不应直接拿到系统服务调用权限。建议抽象为 agent integration：

```text
agents_service.integrations.openclaw
  ├── skill registry
  ├── capability manifest
  ├── prompt adapter
  ├── tool permission policy
  └── result sanitizer
```

接入规则：

- Skill 只能调用 Agents Service 暴露的受控 actions。
- Skill 生成的 preset/spec 必须经过 Strategy Studio validate。
- Skill 触发状态改变动作必须用户确认。
- Skill 运行结果必须进入 agent artifact 和 audit。

## 12. 实施阶段

### Phase 1：Preset 数据化

1. 新增 Strategy Studio preset schema/store/repository。
2. 把前端四个 hardcoded preset 迁移到 YAML。
3. 新增 preset CRUD/validate/import/from-preset API。
4. 前端 Strategy Studio 改为从 API 加载 preset。
5. 增加 `docs/strategy_studio/presets/*` 开发说明。

验收：

- 前端没有业务 preset 硬编码。
- `GET /strategy-studio/presets` 能返回四个系统 preset。
- 从 preset 创建 workflow 后，workflow validate 通过。

### Phase 2：Agents Service 骨架

1. 新增 `cloud/backend/src/agents_service`。
2. 新增 `config/agents_service.env.example` 与 env 生成脚本。
3. 新增 docker compose 服务与 backend runner。
4. 新增 health/ready、agent registry、chat session、runs API。
5. 新增前端 `/agents` 页面骨架。

验收：

- `GET http://127.0.0.1:8113/healthz` ok。
- 前端 `/agents` 能展示 Strategy Studio Agent。

### Phase 3：LLM 迁移

1. 将 LLM provider/prompt/log 能力迁入 Agents Service。
2. 主程序 `/llm/*` 代理到 Agents Service。
3. strategy service 等调用方改为 HTTP 调用。
4. 增加 OpenAI、OpenAI-compatible、Ollama provider。

验收：

- 原 `/llm/templates`、`/llm/run` 兼容可用。
- 新 `/agents/llm/*` 可配置 provider 并试运行 prompt。

### Phase 4：Strategy Studio Agent

1. 实现 StrategyIntent 生成。
2. 实现 Preset YAML 生成/修复。
3. 调用 Strategy Studio preset validate/import/from-preset。
4. 实现 action confirmation 和 run progress。
5. 前端 Chat 工作台展示 artifacts 和进度。

验收：

- 用户一句话能生成 StrategyIntent JSON。
- 用户确认后能导入 preset。
- 用户确认后能基于 preset 创建 workflow。
- workflow validate 通过。

### Phase 5：扩展与治理

1. 增加 agent 权限策略。
2. 增加 audit 查询页面。
3. 增加 backtest/risk/audit agent 设计与只读能力。
4. 规划 OpenClaw Skill adapter。

## 13. 风险与约束

- 不能只靠 prompt 约束输出，必须用 schema 和 Strategy Studio validate 拦截。
- LLM provider 迁移必须保留 `/llm/*` 兼容入口，否则会影响现有调用方。
- Agent 第一阶段不能直连 orders/risk/market-data，避免绕开 Strategy Studio 和风控边界。
- Coded Signal 的 Python 沙箱能力有限，prompt 必须明确可用 builtins/helper。
- Preset 版本必须显式管理，禁止 agent 默认覆盖系统 preset。
- live deployment 必须放到后续阶段，并要求多步确认和 audit。

## 14. 首批需要新增/修改的文件清单

Strategy Studio：

- `cloud/backend/src/strategy_studio_service/schemas.py`
- `cloud/backend/src/strategy_studio_service/repository.py`
- `cloud/backend/src/strategy_studio_service/service.py`
- `cloud/backend/src/strategy_studio_service/api.py`
- `data/strategy_studio/presets/*.yaml`
- `docs/strategy_studio/presets/preset_schema.md`
- `docs/strategy_studio/presets/preset_authoring_guide.md`

Agents Service：

- `cloud/backend/src/agents_service/application.py`
- `cloud/backend/src/agents_service/api.py`
- `cloud/backend/src/agents_service/config.py`
- `cloud/backend/src/agents_service/schemas.py`
- `cloud/backend/src/agents_service/repository.py`
- `cloud/backend/src/agents_service/service.py`
- `cloud/backend/src/agents_service/llm/*`
- `cloud/backend/src/agents_service/agents/*`
- `cloud/backend/src/agents_service/clients/strategy_studio.py`
- `cloud/backend/src/agents_service/prompts/*.md`

Frontend：

- `frontend/src/pages/AgentsPage.tsx`
- `frontend/src/pages/AgentsPage.module.css`
- `frontend/src/services/agentsService.ts`
- `frontend/src/services/strategyStudioPresets.ts`
- 修改 `frontend/src/pages/StrategyStudioPage.tsx`，移除 hardcoded preset。

Server/gateway：

- `src/server/agents.py`
- `src/server/routes/agents.py`
- 修改 `src/server/routes/llm.py` 代理到 Agents Service。
- 修改 `src/server/application.py` 注册 agents route。

运行与部署：

- `config/agents_service.env.example`
- `scripts/env/generate_agents_env.py`
- `scripts/run/backend.sh`
- `docker/docker-compose.yml`
- `.env.example`
- `docs/specification.md`
