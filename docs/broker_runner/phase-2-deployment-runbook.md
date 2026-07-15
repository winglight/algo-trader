# Phase 2 部署与运行手册

> 状态：`DESIGN_APPROVED_AWAITING_PHASE1_ACCEPTANCE`
> 适用范围：Adapter Profile Registry  
> 部署类型：兼容部署；无数据库变更；默认 feature flag 关闭

## 1. 使用条件

只有 Phase 2 开发、测试和人工验收资料完成后才执行本文。设计批准本身不授权部署。

部署前必须确认：

- Phase 1 状态为 `ACCEPTED`；
- 当前策略 deployment 均未处于切换或停止中的中间状态；
- Broker open orders、position 和 connection 状态已记录；
- `config/broker_runner_service.env` 已备份到安全位置且不在文档/日志中暴露凭据；
- watchdog 可用，`SERVICE_WATCHDOG_URL` 指向当前运行环境。

Phase 2 无 DDL/DML，不需要 MariaDB reset 或维护租约。不得以本阶段为理由删除订单或成交数据。

## 2. 默认兼容部署配置

首次部署必须保留当前 entrypoint，并增加：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false
```

此时以下新变量即使存在也不得影响启动：

```env
BROKER_RUNNER_ENABLED_ADAPTERS="sim,ibkr_paper"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="ibkr_paper"
BROKER_RUNNER_ACTIVE_ADAPTER_REDIS_KEY="broker_runner:active_adapter_id"
```

不得在首次部署中创建或修改 Redis active selection key。

## 3. 部署前静态验证

在 `conda activate py311` 环境执行 Phase 2 focused suites、Phase 1 Orders/SDK focused regression、修改范围 compileall，以及：

```bash
./scripts/run/frontend.sh check
```

同时检查：

- profile API fixture 不包含 `entrypoint`、secret、token、password、authorization 或完整 account；
- legacy IB/Sim settings golden fixture 未变化；
- invalid active target 测试没有实例化 Sim；
- `src/server/routes/system.py` 不再以 `PAPER`/`LIVE` 判断 IB。

测试命令的最终精确文件列表在实施完成后的 Phase 2 verification report 中记录，避免本文提前声明不存在的测试文件已通过。

## 4. 通过 watchdog 重启

按照仓库运行约定，容器启动、停止和重启必须委托 `service-watchdog` 的 HTTP action。不得由 backend、前端或其他业务服务直接调用 Docker CLI/API。

部署步骤：

1. 更新挂载代码与 `config/broker_runner_service.env`；
2. 调用 watchdog 对 `broker-runner` 执行 restart action；
3. 等待 watchdog 返回成功；
4. 检查 `GET http://127.0.0.1:8115/healthz`；
5. 检查 `GET http://127.0.0.1:8115/readyz`；
6. 检查 `GET http://127.0.0.1:8115/broker/manifest`；
7. 检查 `GET http://127.0.0.1:8115/broker/profiles`；
8. 检查主 API `GET http://127.0.0.1:8000/system/info` 的 adapter identity。

首次部署的 manifest ID 必须与部署前完全一致。若不一致，停止验收并回滚，不继续测试订单。

## 5. 默认关闭模式验收

验证：

- registry mode 为关闭；
- active manifest 与当前 `BROKER_RUNNER_ADAPTER_ENTRYPOINT` 一致；
- `/broker/profiles` 不暴露敏感字段；
- account summary、positions、open orders 和 connection 接口可用；
- Runner 日志没有 profile configuration error；
- 主程序页面仍显示原 adapter badge，且没有 selector 或切换动作。

只有在上述验证通过后，才允许在独立测试进程验证 registry 模式。

## 6. 隔离 registry 模式验证

Phase 2 不在当前真实 Broker Runner 上切换 active adapter。使用独立端口、独立 Redis DB/key 或测试 double 启动隔离进程，覆盖：

```text
Sim only / key missing
Sim + IB / key=sim
Sim + IB / key=ibkr_paper（可用 fake adapter，避免重复连接真实 Gateway）
invalid ID
missing plugin
invalid active configuration
Redis unavailable
SDK incompatible
```

每个失败场景都必须证明：

- 进程未 ready；
- 没有加载其他 adapter；
- 没有写 Redis key；
- 没有连接真实 broker；
- 日志只有脱敏诊断码。

## 7. 可选开启 registry 模式的后续操作

只有 Phase 2 已验收且另行批准运行变更后，才可在主环境设置：

```env
BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=true
BROKER_RUNNER_ENABLED_ADAPTERS="sim,ibkr_paper"
BROKER_RUNNER_DEFAULT_ADAPTER_ID="ibkr_paper"
```

开启前先只读检查 Redis active key：

- key 不存在：Runner 使用 default，本阶段不写 key；
- key 正好为 `ibkr_paper`：Runner 使用 IB；
- key 为空或为其他值：不得启动，应先人工决定是否删除或修正；
- Redis 不可达：不得启动，不允许临时改用 Sim。

Phase 2 没有切换 API。任何 Redis key 写入都不属于本阶段运行流程。

## 8. 回滚

若默认关闭模式部署失败：

1. 保持订单和数据库不变；
2. 恢复部署前代码；
3. 恢复原 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；
4. 确保 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED=false`；
5. 通过 watchdog 重启 Broker Runner；
6. 复核 manifest、account、open orders、position 和 connection。

若已另行批准开启 registry 模式后失败：

1. 不修改 Redis active key；
2. 设置 registry flag 为 `false`；
3. 明确确认 legacy entrypoint 是预期 adapter；
4. 通过 watchdog 重启；
5. 核对 adapter identity 后再恢复策略。

这里的 legacy 路径是人工配置回滚，不是程序自动 fallback。

## 9. 运行故障诊断

| 症状 | 检查 | 处理 |
| --- | --- | --- |
| duplicate/invalid profile ID | enabled 列表与 discovery 结果 | 修正配置或 package；不删除校验 |
| active profile not enabled | Redis key、enabled 列表 | 人工确认目标后修正，不改用 Sim |
| plugin unavailable | package/entry point 与 SDK 版本 | 安装经批准的固定版本或恢复配置 |
| active configuration invalid | 对应命名空间必填项 | 修正配置，不借用其他 profile 参数 |
| selection store unavailable | Redis URL、网络、认证 | 恢复 Redis；不使用 default |
| manifest identity mismatch | profile ID 与 adapter manifest | 停止运行并修复插件，不改写事件 ID |
| system info 显示 unknown | Runner manifest 可达性 | 恢复服务发现/网络，不从 env 猜测 |

## 10. 部署证据

Phase 2 verification report 至少保存：

- commit/revision、UTC 部署时间；
- 开关状态和脱敏 enabled/default 值；
- watchdog restart operation ID；
- health/ready/manifest/profile/system-info 脱敏响应；
- 部署前后 active adapter ID；
- focused test、前端 check、compileall 结果；
- 隔离 matrix 结果；
- 回滚演练结果；
- 实施偏差和未执行项。

报告通过人工验收后，将本手册状态更新为 `ACCEPTED`。
