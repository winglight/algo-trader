# Agents Service 接入说明

本文档说明 `agents` 服务当前的开发边界、前端调用方式，以及页面内嵌对话框的接入方法。目标是让业务页面能够直接拉起一个轻量的 Agent 对话框，用于生成 preset、驱动 Strategy Studio 工作流相关动作。

## 1. 当前服务边界

- 服务目录：`cloud/backend/src/agents_service`
- 聚合入口：
  - 主程序路由：`src/server/routes/agents.py`
  - 独立服务 API：`cloud/backend/src/agents_service/api.py`
- 当前已注册的核心 Agent：
  - `strategy_studio_agent`

当前前端能稳定依赖的是以下能力：

- `GET /agents`
  - 查询可用 Agent 列表
- `POST /agents/chat/sessions`
  - 创建聊天会话
- `GET /agents/chat/sessions/{session_id}`
  - 获取会话详情
- `POST /agents/chat/sessions/{session_id}/messages`
  - 追加用户消息
- `POST /agents/chat/sessions/{session_id}/actions/{action_id}`
  - 触发指定动作
- `GET /agents/runs`
  - 查看动作运行记录
- `GET /agents/runs/{run_id}/events`
  - 查看动作事件流

注意：

- 当前后端会持久化 `session / message / action run`。
- 当前后端不会在追加消息后自动生成 assistant 回复。
- 因此嵌入式对话框的职责是：
  - 收集用户需求
  - 把消息写入会话
  - 按需触发动作
  - 展示已有消息与运行状态

## 2. Strategy Studio 相关推荐动作

对于 Strategy Studio 页面，建议优先使用以下 action：

- `generate_preset_yaml`
  - 将当前会话中的自然语言需求转换为 preset YAML
- `create_workflow_from_preset`
  - 基于当前 preset 继续触发 workflow 创建链路

如果后续新增动作，前端应把 action 视为后端配置项，不要在页面中硬编码业务语义之外的推断逻辑。

## 3. 前端调用约定

前端统一封装位于：

- `frontend/src/services/agentsApi.ts`

当前常用方法：

```ts
fetchAgents(token)
createAgentSession(token, payload)
appendAgentMessage(token, sessionId, payload)
triggerAgentAction(token, sessionId, actionId)
fetchAgentRuns(token)
fetchAgentRunEvents(token, runId)
```

接入要求：

- 必须携带登录态 `Bearer token`
- 页面内不要直接拼 URL，统一通过 `agentsApi.ts`
- 不要假设某个 Agent 一定存在；应优先匹配 `strategy_studio_agent`，不存在时回退到首个可用 Agent

## 4. 嵌入式对话框接入方法

推荐做法是在业务页内弹出 Modal，而不是跳转到 `/agents` 独立页面。

### 4.1 最小交互流程

1. 打开对话框
2. 调用 `fetchAgents`
3. 默认选中 `strategy_studio_agent`
4. 用户输入自然语言需求
5. 若尚无 session，先调用 `createAgentSession`
6. 调用 `appendAgentMessage` 写入消息
7. 用户点击动作按钮，例如 `generate_preset_yaml`
8. 调用 `triggerAgentAction`
9. 如需更强反馈，再轮询 `runs/events`

### 4.2 推荐 UI 结构

- 左侧：
  - Agent 选择器
  - 动作按钮列表
  - 当前能力说明
- 右侧：
  - 会话消息列表
  - 输入框
  - 发送按钮
  - 动作反馈 / 错误信息

### 4.3 代码示例

```tsx
const session = await createAgentSession(token, {
  agentId: 'strategy_studio_agent',
  title: 'Strategy Studio Preset'
});

await appendAgentMessage(token, session.sessionId, {
  role: 'user',
  content: '生成一个 MNQ 5m 趋势突破 preset'
});

await triggerAgentAction(token, session.sessionId, 'generate_preset_yaml');
```

### 4.4 页面内嵌建议

- 不要把嵌入式对话框实现成全局单例状态，优先挂在具体业务页上
- 对话框内应显式提示：
  - 当前消息只会写入 session
  - action 会进入 run 队列
  - assistant 自动回复链路当前未接入
- 如果页面上下文里已经有对象，例如当前 `preset/workflow/symbol/timeframe`，可在用户发送前拼成首条引导消息，但不要偷偷触发 action

## 5. Strategy Studio 页面集成建议

对于 `/strategy-studio`：

- `Preset 列表` 标题栏的 `新建` 按钮直接拉起嵌入式对话框
- 用户先描述 preset 需求
- 再手动点击 `生成 Preset YAML`
- 生成完成后，再决定是否继续触发 `create_workflow_from_preset`

这样可以把：

- preset 生成
- preset 审核
- workflow 创建

拆成明确的人工确认步骤，避免页面层误以为 Agent 已经自动完成所有链路。
