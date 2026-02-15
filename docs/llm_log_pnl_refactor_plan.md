# Algo Trader LLM/日志/PnL 复盘重构方案

## 1. 目标与范围

本次改造覆盖 4 条主线，按顺序落地：

1. `llm` 公共模块设计与接入（配置、模板、调用、日志）
2. 系统日志公共模块重构（后端接口与前端日志弹窗）
3. screener AI 功能重构（统一调用 llm，日志改为弹窗）
4. PnL Calendar 复盘日志增强（AI 生成、多周期、移动端适配）

并同步更新数据库初始化脚本：`data/mariadb_init.sql`。

## 2. 现状问题

### 2.1 AI 调用分散

- Screener AI 在 `strategy` 服务内有独立配置、调用与日志实现，不能复用。
- News LLM 也有一套独立实现，模板与日志模型不统一。
- PnL Calendar 复盘暂无 AI 能力。

### 2.2 模板不可统一维护

- screener prompt 未在统一配置页做模板化维护。
- 缺乏可扩展模板目录（后续新模块接入会继续复制代码）。

### 2.3 日志弹窗问题

- 模块下拉在选择后会“缩窄”并丢失其他模块。
- 默认持续轮询体验差（无明确开关策略）。
- 日志查看入口分散：screener AI 日志为内联列表，不是统一弹窗。

### 2.4 复盘周期与字段不足

- trade log 仅支持 `daily/weekly`。
- 缺少月/年复盘。
- 缺少“系统及策略改进建议（Markdown）”字段。

## 3. 统一 LLM 公共模块设计

> 新增共享模块：`src/llm`

### 3.1 模块职责

- 统一管理 LLM Provider 配置（URL/Token/Model/Timeout/会话策略）
- 统一管理 Prompt 模板（支持占位符）
- 统一执行请求（模板渲染 + 调用 + JSON 解析）
- 统一调用日志记录/查询（按 module/template/request_id 过滤）

### 3.2 配置与模板存储约定

- 使用 `config` 表存储 JSON 配置（复用现有机制）
- 约定 key：
  - `llm.provider.config`
  - `llm.prompt.templates`
- 模板结构：
  - `id`：模板唯一 ID
  - `module`：业务模块标识（如 `screener`, `pnl_review`）
  - `name`
  - `description`
  - `template`（支持 `{{variable}}`）
  - `output_schema_hint`（可选）
  - `enabled`
  - `updated_at`

### 3.3 调用日志约定

- 日志文件：`logs/llm_requests.log`（轮转）
- 字段：
  - `id`, `timestamp`, `module`, `template_id`, `status`, `duration_ms`, `model`
  - `request_payload`, `response_payload`, `error`
  - `request_id`（可选）
- 对 token/password 等敏感字段脱敏。

### 3.4 API 设计（strategy service）

- `GET /llm/config`
- `PUT /llm/config`
- `GET /llm/templates`
- `PUT /llm/templates`
- `GET /llm/logs?module=&template_id=&limit=&day=`
- `POST /llm/run`
  - 入参：`module`, `template_id`, `variables`, `request_id`
  - 出参：`ok`, `text`, `json`, `log_id`, `error`

> screener AI 与 PnL AI 均通过该统一入口执行。

## 4. 日志公共模块重构

### 4.1 后端 `/system/logs` 修复

- 返回 `available_modules` 时，不受当前 `module` 过滤影响。
- `source.paths` 与 `available_modules` 分离：
  - `source.paths` = 当前查询来源
  - `available_modules` = 系统可选模块全集

### 4.2 前端日志弹窗修复

- 模块下拉改为使用后端 `available_modules`，不再因筛选丢失。
- `autoTail` 默认关闭，用户手动开启后才轮询。
- 分页非第 1 页强制关闭 tail（保留现有策略并明确化）。

## 5. Screener AI 重构

### 5.1 调用链路

- 保留前端入口（策略编辑弹窗中的 AI 生成）
- 后端改为通过 `llm.run` + `screener` 模板生成
- 现有 `screener/metadata` 继续用于构建上下文

### 5.2 配置页改造

`ConfigurationModal` 增加统一 LLM 配置区：

- Provider 配置（URL/Token/Model/Timeout/New Session）
- Prompt 模板管理列表（可新增/编辑/启用）
  - 至少包含：`screener`、`pnl_review`

### 5.3 Screener AI 日志查看

- 原内联日志区替换为“查看日志”按钮
- 点击后打开统一 `LLM 日志弹窗`
- 支持按 `module=screener` 过滤

## 6. PnL Calendar 复盘功能设计

### 6.1 周期扩展

trade log `type` 扩展为：

- `daily`
- `weekly`
- `monthly`
- `yearly`

### 6.2 AI 生成功能

在复盘新增/编辑弹窗中加入：

- `AI 生成` 按钮（可重复使用）
- 每次生成结果覆盖当前表单
- `查看 AI 日志` 按钮（弹窗）

### 6.3 AI 请求拼接内容

点击 AI 生成后，拼接并发送：

1. 对应周期订单记录（按日/周/月/年区间）
2. 策略描述与当前参数（来自 strategy 服务汇总）
3. 订单表结构（含字段注释）
4. 复盘日志表结构（含字段注释）
5. 依据模板渲染后的 prompt

### 6.4 AI 返回映射

- AI 返回 JSON（结构由模板约束）
- 自动填充复盘表单字段
- 新增字段：`system_strategy_improvement`（Markdown 文本）

### 6.5 移动端适配

- 复盘弹窗布局改为可折叠分区 + 单列优先
- 按钮区在小屏下固定到底部并允许换行
- 文本域最小高度与滚动行为优化

## 7. 数据库变更

更新 `data/mariadb_init.sql`：

1. `trade_logs.type` 支持新周期值（应用层校验）
2. 新增字段：
   - `system_strategy_improvement TEXT NULL`
   - `llm_log_id VARCHAR(64) NULL`

并同步后端模型/仓储与前端类型。

## 8. 兼容性与迁移策略

- 保持既有路由可用，新增统一 LLM 路由；screener 旧调用平滑切到新实现。
- 旧数据无需迁移脚本（新增字段可空）。
- 若模板为空，内置默认模板兜底（screener/pnl_review 各一份）。

## 9. 开发顺序（严格执行）

1. 设计并实现 `llm` 公共模块（后端 + 配置页模板维护）
2. 重构系统日志模块与日志弹窗
3. 重构 screener AI 调用与日志查看弹窗
4. 实现 PnL Calendar AI 复盘 + 月/年复盘 + 移动端适配
5. 更新 SQL/模型/接口类型并联调

## 10. 验收点

- 配置页可维护 LLM provider 与多模板（含占位符）。
- Screener 与 PnL 均通过统一 llm 模块调用。
- 日志弹窗：模块不丢失、默认不轮询、可按模块查看。
- PnL 复盘支持日/周/月/年，支持 AI 多次覆盖生成。
- AI 返回可填充“系统及策略改进建议（Markdown）”。
- `data/mariadb_init.sql` 已同步更新。
