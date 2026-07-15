# Phase 2 Adapter Profile Registry 验证报告

> 状态：`ACCEPTED`  
> 验证日期：2026-07-15  
> 部署状态：默认关闭兼容部署已执行；未启用 registry mode；未修改实际 active adapter selection

## 1. 验证结论

Phase 2 开发范围已完成并通过静态、单元、contract 和前端构建验证。当前实现满足“默认关闭、单 active profile、启动时只读选择、无效目标 fail-closed、无运行时切换 API、无自动 fallback”的批准边界。

默认关闭部署已执行。Docker Desktop 重启后的宿主机端口转发已恢复，Broker Runner、Orders、主 API 和主前端均已完成最终运行核对。部署期间发现的 Cloud watchdog 配置缺陷和 Orders 历史成交回放告警缺陷均已修复、测试并在线复现验证。用户已于 2026-07-15 明确回复“Phase 2 验收通过，开发phase3”，Phase 2 正式验收为 `ACCEPTED`。

## 2. 已完成范围

- 新增严格的 adapter profile ID、定义、状态和脱敏只读投影模型；
- 新增 `sim`、`ibkr_paper` 内建 allowlist，以及标准 Python entry point group `algo_trader.broker_adapters`；
- 新增 profile-scoped 配置解析，registry 模式下拒绝非法布尔值、重复/未知 profile、非法数值和 default/enabled 不一致；
- 新增 Redis active selection 只读 store，明确区分 key 不存在、空值、非法值和 store 不可达；
- 将 adapter 实例化移动到 Broker Runner lifespan，selection/profile 校验完成后才注册服务并启动唯一 active adapter；
- 新增只读 `GET /broker/profiles`，不提供写入、activate 或 switch API；
- 主程序 `/system/info` 改为以运行中 manifest 为唯一 adapter identity 来源，manifest 不可达时返回 `unknown`；
- 前端系统信息类型可表达任意 adapter ID，并保留现有 IBKR Paper/Sim 展示行为；
- 更新配置模板、env 生成器、Broker Runner 文档、adapter 开发规范和总规格文档。

Phase 2 未增加 Alpaca 依赖或凭据，未迁移 IB 源码，未修改 Orders/MariaDB schema，未修改安装器，未增加顶部 adapter selector。

## 3. 自动化验证证据

### 3.1 Broker Runner、IB 精确取消与 system projection

执行：

```bash
PYTHONPATH=packages/broker-sdk conda run -n py311 pytest -q \
  tests/broker_runner \
  tests/test_ib_client_order_submit_ack.py \
  tests/test_server_routes_system_notifications.py
```

结果：`70 passed in 25.55s`。

覆盖重点：

- legacy 模式忽略不完整 registry 变量；
- registry enabled/default/profile ID 严格校验；
- Sim/IB 配置命名空间隔离；
- Redis key missing/empty/unavailable 语义；
- unknown、duplicate、missing package、manifest identity mismatch；
- profile API 只有一个 active profile，且不暴露 entrypoint/settings/native capability；
- Alpaca Paper manifest fixture 不再被推断为 IB；
- manifest 不可达返回 unknown；
- Phase 1 IB 单笔精确取消异步执行回归。

### 3.2 Orders/SDK 回归

初始执行 Phase 1 Orders/SDK focused suite，结果：`144 passed in 0.96s`。

部署期间修复历史成交 replay 告警后再次执行：

- `tests/orders`：`148 passed`；
- `tests/orders/test_sync_backfill_lookback.py` 与 `tests/test_ib_client_order_submit_ack.py` focused suite：`26 passed`；
- IB 回调 focused suite：`17 passed`。

新增回归覆盖：poll 结果不重试、跨 Redis 边界的 execution/commission 历史回调不告警不缓存、同步开始后的实时成交仍可缓存和重试、IB `reqId=-1` 实时回调保持 retryable。

### 3.3 前端检查

执行：

```bash
./scripts/run/frontend.sh check
```

结果：ESLint `--max-warnings 0` 通过；TypeScript/Vite build 通过，`405 modules transformed`。

### 3.4 Python 编译检查

执行：

```bash
conda run -n py311 python -m compileall -q \
  src/broker_runner \
  src/server/routes/system.py \
  scripts/env/generate_broker_runner_env.py
```

结果：通过，无输出。

### 3.5 配置生成与补丁检查

- env 生成器已在临时输出文件验证，可生成 registry flag、enabled/default 和 Redis selection key；
- `git diff --check` 通过；
- 实际 `config/broker_runner_service.env` 未加入 registry 变量；模板默认值为 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false`。

## 4. 安全与兼容性核对

| 核对项 | 结果 |
| --- | --- |
| 默认 flag 关闭 | 通过；模板为 `false`，实际运行配置未改 |
| Legacy entrypoint | 保留，flag 关闭时仍是唯一启动来源 |
| 自动 fallback | 不存在 |
| Redis selection 写入 | 不存在；store 只定义 `read_active_profile_id` |
| 多 adapter 同时实例化 | 不存在；仅 active profile 调用 factory/start |
| 远程 entrypoint 注入 | 不存在；只接受内建 allowlist/安装包 entry point discovery |
| Secret/entrypoint API 暴露 | focused tests 已拒绝 |
| Runtime switch API | 不存在 |
| 数据库变更 | 无 |
| Alpaca/安装器/UI selector | 不在本阶段，未实现 |

## 5. 部署证据

部署 revision：`c8cb0bd86237530f564538d75f7f3c1f80660eee`，工作区包含本报告所列 Phase 2 未提交变更。

### 5.1 部署前基线

- manifest：`adapter_id=ibkr_paper`、environment `PAPER`、protocol `1.0`；
- Broker connection：connected，client ID 40；
- Broker open orders：0；Orders active orders：0；
- MNQ position：0；
- 普通策略 enabled：0；running Strategy Spec deployments：0；
- 实际配置已备份到 `/private/tmp/broker_runner_service.env.phase2-predeploy-20260715`，备份未写入仓库。

### 5.2 配置与 watchdog 操作

实际 `config/broker_runner_service.env` 增加：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
```

- 2026-07-15T06:43Z：调用 `POST /watchdog/actions/services/broker-runner/restart`；HTTP 200，`succeeded=true`，duration `10378.687 ms`；
- 2026-07-15T06:45Z：为部署主程序 system projection，调用 `POST /watchdog/actions/services/api/restart`；HTTP 200，`succeeded=true`，duration `10330.390 ms`；
- watchdog 当前响应不提供 operation ID，故以 UTC 时间、service、action、duration 和响应结果作为操作标识；
- API action 映射到共享 `algo-trader-backend` 容器，因此相关后端端口出现一次共同启动窗口。

### 5.3 成功运行证据

Broker Runner 重启后曾成功验证：

- `/healthz`：ok；`/readyz`：ready、IBKR connected；
- `/broker/manifest`：部署前后均为 `ibkr_paper`；
- `/broker/profiles`：`registry_mode=false`，唯一 active profile 为 `ibkr_paper`，configured/installed 均为 true；
- profile capabilities 不包含 `native`，响应不包含 profile entrypoint 或配置值；
- Broker open orders：0；MNQ position：0；
- 新版主程序 `/system/info` 经 `http://127.0.0.1:5173/system/info` 成功返回 `kind=ibkr_paper`、environment `PAPER`、status `active`，不再使用旧 `kind=ib` 推断；
- Broker Runner 当前日志未发现 `broker.profile` startup/configuration error。

部署后隔离 profile 测试：`17 passed in 2.53s`。

### 5.4 已恢复的 Docker Desktop 端口转发异常

中间复核期间，Docker Desktop 进程虽监听 5173/8000/8115 等端口，但宿主机连接一度返回 connection refused；同时 service-watchdog 容器网络采样显示核心服务 HTTP 200。用户重启 Docker Desktop 后端口转发恢复。

最终复核（2026-07-15T08:53Z）结果：主前端 `/` HTTP 200；前端代理 `/system/info` 成功返回 `broker_adapter.kind=ibkr_paper`；Broker manifest/profiles/positions 均可访问。因此该降级项已解除。

### 5.5 Cloud watchdog 配置缺陷修复

部署期间 `cloud-service-watchdog` 曾因只配置 `CLOUD_REDIS_URL`、而本地 license state 强制读取 `REDIS_URL` 启动失败。已完成：

- 新增 `cloud/scripts/run/service_watchdog.sh`，显式将 `CLOUD_REDIS_URL` 映射为 `REDIS_URL`，两者都缺失时 fail-closed；
- Compose 改为调用该脚本，避免依赖内联 shell 展开；
- Cloud watchdog state/collector queue 改为独立路径，避免与本地 watchdog 共用文件；
- Cloud compose 配置测试 `5 passed`，脚本语法和 compose 渲染检查通过；
- 用户重启容器后 `logs/cloud_service_watchdog.state.json` 已生成，确认新配置已加载。

### 5.6 Orders 历史成交 replay 告警修复

原告警 `adapter_order_id=17780` 的根因不是活动订单丢失，而是 Phase 1 维护期间直接经 Broker Runner 提交的安全平仓单不在 reset 后的 Orders 表中；Orders 启动同步又会同时收到 poll 返回及 IB `commissionReportEvent`/`execDetailsEvent` 历史回调，后者被误判为实时未匹配事件，产生 warning、缓存和重试。

修复边界：

- poll 返回仍执行完整匹配，但未匹配 replay 只计汇总，不进入实时 retry buffer；
- Orders 记录每次 broker sync 的 UTC 开始边界；仅当 execution/commission 回调的成交时间不晚于该边界时标记为 replay；
- 同步开始后发生的实时成交仍保持原缓存与重试行为；
- warning 增加 `source` 诊断字段。

在线部署全部通过 service-watchdog 执行。最终一次 Orders 重启后，08:49Z 至 08:53Z 未再出现 `Failed contextual match`；Orders `/healthz` 为 ok，Redis/数据库依赖均为 true；Broker open orders、Orders Submitted、Orders PendingSubmit 均为 0；MNQ position 为 0。

## 6. 实施偏差与待办

Phase 2 功能范围没有扩大。部署中发现的运行缺陷按用户“发现 bug 即修改”的授权完成修复；这些修改不启用 registry mode、不改变 active adapter、不增加运行时切换能力。

Phase 2 已完成人工验收。主页面 HTTP 200 和 system projection 已验证；后续不得在未审核的 Phase 3 中改变 active adapter 或删除 legacy IBKR 实现。

## 7. 后续处理建议

Phase 3 可进入最终实施方案审核，但在 Phase 3 方案获批前仍不得启用 registry mode、写 Redis active selection key、切换 IBKR entrypoint 或删除 legacy 实现。
