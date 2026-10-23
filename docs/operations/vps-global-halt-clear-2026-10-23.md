# VPS 全局停牌解除后重现（2026-10-23）

## 当前状态：后端自动持久化默认配置

用户反馈初次修复导致账户设置页返回 409，并明确要求：缺少账户风控配置时应由后端自动生成、保存并实际执行默认值。已修正 `GlobalRiskCache.load_settings()`：账户记录不存在时使用 Redis `SET NX` 保存完整默认配置，再读取存储中的胜出记录；不会覆盖已有配置或并发保存的自定义配置。未绑定账户不生成配置，已有损坏记录仍按验证错误处理，遗留适配器规则不作为配置来源。

默认配置：回撤 5%、连续亏损 3 笔、连续亏损 2 天、暂停 1 天，单笔/每日金额限制为 null，周末强平 false。设置页和后台评估都读取同一个账户持久化键。同时补齐 SDK 的 `GlobalRiskSettingsResponse.defaults/defaultsVersion`，防止 API 丢弃后端默认值元数据而导致“恢复默认”按钮不可用。

线上 12:26:49 北京时间验证 Redis 完整七字段与设置接口一致，诊断为 `CONFIGURED / EVALUATED`；12:30:53 再次经 API 容器真实 SDK 验证默认元数据完整，停牌仍为 `daily_halt=false, halt_until=null`。原登录会话中的故障表单重试返回 200；切换基本设置后重新打开风控设置，显示 5/3/2/1，恢复默认和保存按钮均可用。本次修正未修改前端源码或用户自定义参数。

本次针对性后端/网关回归 129 通过，SDK 55 通过，Cloud 28 通过，账户设置测试文件与 35 项停牌前端测试通过。扩大风控回归为 836 通过、52 跳过、3 失败；三个失败在修改前的 `HEAD` global_state 实现下同样复现，分别为既有 exposure schema 比较和两个过时 global-risk fixture，未宣称全量通过。一个需要 msgpack 的 Guardian/MariaDB 集成文件因本地依赖缺失未纳入扩大批次。

当前修复镜像为 `ati-account-defaults-risk:20261023`、`ati-account-defaults-backend:20261023`；前端仍为上一阶段镜像。第二阶段备份和部署包在 VPS `~/ati-local-runtime/hotfixes/account-risk-defaults-20261023/`，本地证据在工作区 `output/account-risk-defaults-20261023/`。恢复该目录最初的 `compose-override-before.yml` 到运行目录覆盖文件，并重建 `backend risk-service` 可回滚第二阶段；下次正式发布须纳入本节修正并清理热修复镜像覆盖。

下文保留初次发布的故障分析和验证经过，其中“需手动补配置”是当时行为，已由本节的后端初始化逻辑取代。

## 根因与实证

故障账户：`9751fa6a-4176-4d6c-9952-e28b5fc506ed`（IBKR Paper）。检查期间账户 scope 始终为同一个已验证的 v2 scope。

1. **重置确实执行，但旧版后台重新触发。** VPS 运行 0.1.67；账户级 `risk:broker_account:settings:<id>` 不存在。后台无显式账户参数的评估会从 `risk:account:settings:ibkr_paper` 回退读取遗留 3% 回撤配置，而指定账户的详情/设置接口读不到配置后展示 5% 默认值。实际回撤约 3.3333%，所以重置后下一次账户更新又触发 3% 规则。11:48:47 北京时间的触发快照记录 3% 阈值，而同次诊断顶层阈值为 5%。
2. **主页展示没有读取实际停牌状态。** Dashboard 原先只要找到未读 `GLOBAL_TRADING_HALTED` 通知就显示停牌横幅。历史通知不会因解除停牌而消失，因此即使 Redis 已解除也会继续显示。
3. **已有 BUG-350 修复尚未部署，SDK 合同也未补齐。** 主仓库已有 `af172394d` 的移除遗留/默认策略回退修复，线上仍是旧实现。当前 SDK 的诊断模型不接受未配置时的 null 阈值/检查结果，直接只更新 Risk 会使 API 解析失败。

12:00 北京时间，更新前的旧进程还按遗留连亏天数规则生成了至 10 月 26 日的全局停牌；此状态在更新后保留，随后通过指定账户 clear 接口明确解除，没有借重启或配置缺失自动清除。

## 修复

- Risk 部署当前已测试的账户策略读取、验证、缺失配置告警及诊断实现，共四个相关源文件；没有迁移或自动保存遗留阈值。
- SDK 允许未配置诊断的 null 阈值/触发字段，并保留 `settings_status`、`evaluation_status`、`settings_problem`。线上仅替换旧 SDK 的三个诊断模型类，保留其余运行时代码。
- Dashboard 改为读取当前选中账户的真实诊断；账户切换、停牌通知、解除成功、窗口重新获得焦点及停牌窗口到期时刷新，丢弃旧账户/旧请求响应。历史通知是否已读不再决定横幅。
- 详情把 null 检查结果显示为“未评估”，明确提示缺少完整账户配置。
- 解除时只清除目标账户的停牌字段、触发快照及通知去重 token，使未来真正重新触发时可产生新通知。历史通知、账户策略、权益与连亏历史保持不变。

## 验证

| 检查 | 结果 |
| --- | --- |
| Risk、账户隔离、停牌持久化及 API 路由回归 | 101 通过 |
| SDK 诊断代理与账户 scope 回归 | 54 通过 |
| 前端横幅和解除流程回归 | 35 通过 |
| Cloud 直接消费者风控回归 | 28 通过 |
| 前端类型检查、生产构建、三个仓库 diff 空白检查 | 通过 |
| 修复镜像内 Risk/API 导入和 nullable 模型验证 | 通过 |

新增回归覆盖：清除后连续账户更新、遗留 3% 不重新生效、显式 5% 策略隔离、未配置诊断经过真实 SDK 客户端、旧未读通知、真实新停牌、解除后重新加载、切换账户后的迟到响应。

线上于 **12:07:54 北京时间**执行一次目标账户解除，返回 `cleared=true`。至 **12:10:11**再次读取：

```json
{"daily_halt":false,"halt_active":false,"halt_until":null,"trigger_snapshot":null,"settings_status":"ACCOUNT_RISK_SETTINGS_REQUIRED","evaluation_status":"NOT_EVALUATED"}
```

真实权益快照计数从 18 增至 20，仍保持解除，scope 不变。原 Chrome 登录会话刷新后主页无停牌横幅；重新打开历史停牌通知的详情显示 **Not Triggered**，有效至/触发摘要为空，当前检查显示 **Not evaluated**。认证 API 的诊断请求返回 200。

账户配置实际仍缺失，必须由用户明确保存完整账户风控参数后才会恢复这些策略检查；本次没有替用户选择阈值。日志另有更新前已存在的 account positions 请求超时，不属于本次停牌问题，不宣称本次修复了该超时。

## 发布与回滚

仅重建 API、Risk、Frontend，保留其他交易服务和 Cloud 容器。修复镜像：

- `ati-halt-fixed-backend:20261023`
- `ati-halt-fixed-risk:20261023`
- `ati-halt-fixed-frontend:20261023`

前端公开版本：`0.1.67+global-halt.20261023`。Risk 两个主要源文件 SHA256 与本地逐字一致。原镜像分别保留为 `ati-halt-parent-{backend,risk,frontend}:20261023`。

VPS 备份及构建/发布记录：`/home/ubuntu/ati-local-runtime/hotfixes/global-halt-20261023/`，权限仅当前用户。目录保留原 Compose、容器配置、完整构建包、构建日志、激活日志和 `rollback.override.yml`。发布入口会在健康检查失败时自动切回原镜像。

人工回滚：将该目录的 `rollback.override.yml` 复制到运行目录 `docker-compose.override.yml`，然后在运行目录执行：

```bash
docker compose up -d --no-deps --no-build --pull never backend risk-service frontend
```

下次正式交易版本应纳入 BUG-350、SDK 诊断合同和本次前端修改；正式升级前移除这三个热修复镜像的 override，避免覆盖新版本。源码变更保留在当前工作区，未提交或推送。

本地详细证据：工作区 `output/global-halt-fix-20261023/`，含修改前线上源码/配置键值、测试日志、构建包及清除后多次 readback。没有复制 VPS 密钥或敏感配置到本地证据。
