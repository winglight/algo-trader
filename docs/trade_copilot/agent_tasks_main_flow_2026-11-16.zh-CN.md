# Agent 定时任务主流程验收（2026-11-16）

## 实现及归属

定时任务 API、执行时钟和持久化在独立 Agent 容器的 `worker_orchestrator.agent_tasks` 中实现，保存在 Agent 自有 SQLite 协议日志。不是 Codex 自带调度器，也不是 Copilot 调度器。Copilot 通过原生会话 v2 转发 `task.create/list/update/cancel`，交易系统仅保留请求回执及事件投影；没有新建系统策略、部署或定时调度实体。

Copilot 界面的保存与修改都默认暂停，需单独启用。修改、暂停及取消不打断已经开始的原生轮次。任务执行仍使用相同原生会话、工作区、工具、MCP 和审批；原生结果不明确的发送不自动重放。浏览器数据更新由推送事件驱动，没有页面状态轮询。

MCP `local_order_intent` 要求 source=agent，不接受系统策略、workflow、node 或 metadata 覆盖。原生订单来源持久化为 agent，界面显示 Agent，Agent 任务 runId 保留在原生订单载荷。原生 Risk 仍负责最终裁决。工具合同变更改变 operation identity，既有授权不会被静默扩大。

Codex 0.160.0 实测发现 MCP 调用通过 `mcpServer/elicitation/request` 请求审批；已补齐容器、backend、界面的转发与回复。仅按原生请求提供本次/会话/持久授权选择，默认仅本次；确认范围原样交由 Codex 保存，不改变 MCP 与原生 Risk 权限。原生协议依据固定版本 schema 与官方实现：
https://github.com/openai/codex/blob/rust-v0.160.0/codex-rs/tui/src/bottom_pane/mcp_server_elicitation.rs

## 真实容器验证

`tests/native_agent_schedule_smoke.py` 在正式构建的 Codex 镜像中运行，没有 Copilot 服务、生产数据库或券商连接。任务以真实执行时钟唤起真实 Codex App Server 原生轮次，经原生审批调用一次声明的 MCP 订单意图夹具（source=agent），夹具返回明确的原生风控拒绝，轮次完成；随后完成修改、启用、取消、重启和回读。

2026-11-16 通过的原生回执：

- native session：`01a1e448-745b-79a0-b5d3-9aca5da396dd`
- native turn：`01a1e448-8aee-7df2-bc90-28ff722e7013`
- MCP 夹具调用一次，拒绝码 `DECLARED_NATIVE_RISK_REFUSAL`，券商提交数零。
- 重启后原生轮次 ID 和取消状态一致。

Agent 任务/协议测试 4 项、共享数据库原生通道测试 2 项、MCP 原生合同测试 5 项、订单 Agent 来源测试通过；前端任务与 MCP 审批 DOM 测试、类型检查、构建通过。没有声称完成真实券商成交。Claude 不属于本次原生实测范围。

## 现网页面实测

2026-11-16 通过现网页面创建 `00d233beb8254298ac66f2f66ca0dc43`，保存回执 enabled=false；单独启用后，关闭 Copilot 面板，Agent 在指定时间独立执行，仅回复指定文字，没有调用工具或下单。原生 session 为 `01a1e453-a9d9-7b12-aef7-5048e1801019`，原生 turn 为 `01a1e455-f18c-7251-a75f-f96d66d769c2`；回读为 completed，原生错误为空。

现网回读同时发现：证书正常续期重连后，backend 只推送断开/业务事件，没有推送空闲连接已就绪，页面会缓存离线状态。补齐反向握手成功后的 transport 推送；真实 TLS WebSocket/MariaDB 回归验证初次连接和空闲重连均发出就绪通知，原生 turn 不重放。页面据此单次补读，不增加状态轮询。

现网测试任务已通过页面取消：`canceled`、`enabled=false`。唯一执行记录保留，计划时间和实际开始均为 2026-11-16 12:30 UTC，约 5 秒后 completed，native turn ID 与上述回读一致。没有保留启用的测试定时任务。部署中登录续期的临时 502 触发现有会话恢复保护，使用已有 Retry session 恢复同一登录，没有修改登录策略或交易辅助 OFF 配置。

最终应用发布包括 `34e0c63d`（backend 重连推送）、`d56c9fd`（前端任务/审批）、`f21b118`（共享 Agent 来源）、`9af431f`（期权评估记录）。本机 Agent 运行 `ati-local-agent:codex-arm64-10e404b5f9db983f`，客户端来源 `7a9984853906`。各仓库工作树干净；隔离测试数据库与原生实测容器已清理。
