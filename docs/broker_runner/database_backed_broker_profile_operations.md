# 数据库化 Broker Profile 运维手册

本文配套 `database_backed_multi_account_adapter_management_design.md` 的 Phase A–F 实现。它只说明部署、迁移、IBKR 单例换号、备份恢复和故障处置；不授权连接真实账户、提交订单或绕过 controlled-release gate。

> 当前账户规则（2026-10-21）：所有账户均无需 validate/verify。账户验证接口、
> `verified` 状态门槛和验证标记已删除；旧数据库中的验证状态、时间戳不再参与运行判断。
> active profile 在连接启动后读取首次账户快照，并自动登记券商返回的唯一账户身份，
> 不依赖后续账户数值变化事件。Gateway 或数据库尚未就绪时后台重试，重试期间不重启券商连接。
> 统计 GET 只读已持久化身份，不触发券商读取。统计、订单历史和风控
> 仍按实际账户隔离；缺少或冲突的账户数据报告 unavailable，不要求人工验证。
> 账户号和券商凭据直接保存在本地数据库，不使用应用层加密或账户密钥。
> 旧密文仅保留为历史数据；连接券商后自动登记当前账户。历史订单不自动迁到新身份。
> API Profile 若只剩旧密文凭据，需要在账户管理中重新填写；部署 env 凭据可由 bootstrap 导入。
> 新安装 schema 不再创建 `first_verified_at` / `last_verified_at`，旧列无需迁移即可使用。

## 1. 部署前检查

数据库模式要求以下配置：

```text
BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED=true
MARIADB_URL=...
BROKER_RUNNER_ADMIN_TOKEN=...
```

`BROKER_RUNNER_ADMIN_TOKEN` 只在主 API 与 Broker Runner 的内部网络请求中使用。该 token 不得写入日志、命令行参数或备份说明文件。

上线顺序：

1. 备份数据库、根 `.env`、`middle/.env` 和 Broker Runner Profile 状态目录。
2. 应用 `data/algo_trader.sql`，它只新增幂等的 Broker Catalog/Profile/Account/Fund/Equity/Operation 表。
3. 安装已审核的 Adapter 软件，禁止从网页传入 package、image、entrypoint、command、volume 或 host path。
4. 在 Broker Runner 镜像内运行 `scripts/maintenance/bootstrap_broker_profiles.py`，先 seed installed Catalog，再导入 legacy Profile。
5. 验证 `/healthz`、`/readyz`、主 API 的 `/runtime/broker-adapter-types` 和 `/runtime/broker-accounts`。
6. 确认 active Profile 的 Adapter、账户掩码、首个 Broker fund snapshot 和 Redis active selection 一致后，才恢复策略运行。

数据库不可用、内部 token 缺失、active Profile 的真实账户数据缺失或不一致时，数据库模式必须 fail closed；不得静默回退到旧 env 开始交易。只有显式关闭数据库 Profile flag 才会进入 legacy 模式。

## 2. 安装与迁移

Public 安装器会生成内部管理 token、应用 schema，并在 Adapter 安装完成后运行 bootstrap。Catalog 的 `available` 只由安装/更新流程写入；网页只能创建已安装、`available=true`、`api_multi_account` 的 Profile。

Legacy 导入遵循以下规则：

- Profile ID 保持稳定；同名记录存在时不重复创建。
- credential 直接保存于 `broker_adapter_profile_credentials.secrets_json`，与公开 `config_json` 分开。
- Broker account identity 直接保存于 `broker_accounts.broker_account_ref`；无密钥 SHA-256 仅作唯一索引，前端列表仍显示掩码。
- IBKR 只导入一个 `deployment_singleton` Profile。
- ProjectX 导入时拥有独立的 dry-run/provider-risk/pending-intent 状态路径；`provider_api` 会被降为 disarmed `read_only`，不会因迁移自动 armed。
- bootstrap 成功后写 marker；失败不会删除 legacy 配置，因此可以修复后重跑。

更新安装器可以追加 Adapter，但取消勾选不会卸载已安装 Adapter，也不会删除 Profile、credential 或历史权益。

## 3. API Profile 日常操作

管理员从顶部 Adapter 下拉框的唯一 “Manage broker accounts…” 入口打开独立弹窗。创建、更新和删除请求必须带 `Idempotency-Key`；更新和删除还必须带当前 revision 的 `If-Match`。revision 冲突时刷新后重新编辑，不能覆盖较新的 credential。

Credential 更新必须显式选择 keep、replace 或 clear。API response、WebSocket operation 和 audit 事件只包含 Profile ID、operation ID、状态和 revision，不包含 secret 或完整 Broker account identity。

Activate 复用现有 switch gate 和 preflight，目标只需要已安装并具有完整的本地配置。活动订单和运行策略继续阻止切换；账户验证、目标预连接和资金快照不作为启用门槛。

删除是 disable + soft delete。active、deployment-managed 或 revision 不匹配的 Profile 不能删除；账户资金、权益快照和 operation 历史保留，Profile ID 不复用。

## 4. IBKR 单例账户重配

IBKR 由单一 Gateway 和单一 deployment-managed Profile 管理。网页没有新增账户或修改 credential 按钮，也不得动态创建第二个 Gateway。

在 Public 部署目录的宿主机终端运行：

```bash
./scripts/reconfigure_ib_account.sh
```

脚本会交互读取新用户名、密码和 VNC 密码，不接受 credential 命令行参数。执行前它会检查：

- Redis switch gate 可用且通过 `SET NX` 独占取得；
- 没有运行策略、活动订单或非零持仓；
- 根 `.env`、`middle/.env` 和当前 secret-free Profile 投影已备份。

随后脚本原子更新 env，重建唯一 `ib-gateway`，再重建 Broker Runner、Account 和 Market Data，验证预期账户身份与第一条资金快照，最后将 deployment Profile 明确 rebind 到新账户并释放 gate。

任一步失败时，脚本恢复旧 env 和服务并尝试重新验证、rebind 旧账户。只有旧账户验证成功才自动释放 gate；验证失败时保留 gate，等待人工恢复，禁止带着不确定账户继续交易。

## 5. 备份与恢复

数据库备份必须包含全部 `broker_*` 表。无需恢复账户加密密钥。恢复顺序：

1. 停止策略和会产生交易请求的服务，并取得 switch gate。
2. 恢复数据库、根/中间层 env 和 Profile 状态目录。
3. 确认券商连接配置和 Profile 凭据已恢复。
4. 启动 Broker Runner，确认 Catalog installed 状态与实际软件一致。
5. 等待 active Profile 的账户数据，核对账户身份 和首个 fund snapshot。
6. 启动依赖服务；全部 ready 后才释放 gate。

回滚到 legacy 模式只允许作为显式部署决策：先停止交易、保留数据库历史，再关闭 `BROKER_RUNNER_DATABASE_PROFILE_REGISTRY_ENABLED` 并恢复旧 env。不得通过数据库故障自动回退。

## 6. 故障处置

| 现象/代码 | 处理 |
| --- | --- |
| `ADAPTER_NOT_INSTALLED` | 使用一键安装器 update 安装该 Adapter；网页不能下载或安装软件。 |
| `BROKER_PROFILE_REVISION_CONFLICT` | 刷新 Profile，核对 revision 后重新提交。 |
| `BROKER_ACCOUNT_IDENTITY_CHANGED` / `MISMATCH` | 保持 gate；确认 Broker 登录账户。API-managed 账户通常新建 Profile，IBKR 使用维护脚本恢复或明确 rebind。 |
| fund state `stale` / `degraded` | 检查 Broker account API、时钟和 inactive collector；禁止用 Orders PnL 填补权益缺口。 |
| `BROKER_PROVIDER_API_DISARMED` | 保持 read-only；只能走 ProjectX 专用 attestation、template hash、equity floor、soak 和 canary 审批流程。 |
| IB 脚本回滚后 gate 保留 | 不手工删除 gate。恢复旧 Gateway，完成账户与资金快照验证后再按受控恢复流程释放。 |
| 旧加密记录缺少明文账户号或凭据 | 已连接账户会自动登记；旧订单保留在旧身份下。API 凭据在账户管理中重新填写，或由部署配置导入，无需密钥。 |

排障日志只记录错误代码、Profile ID、operation ID 和 correlation ID。不得输出 credential、完整账户号、HTTP Authorization/header 或 env 文件内容。

## 7. 本期边界

PnL Calendar 的按账户分享/Equity Curve 是后续 Phase H，多账户全局 Risk 聚合是后续 Phase I。本期只建立权威 Profile、Broker Account、Fund Snapshot 和纽约日 Equity Ledger，保持 Orders、Risk、Strategy、Account 与现有 PnL Calendar 合同兼容。

