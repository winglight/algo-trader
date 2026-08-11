# Phase 3 — Screeners 独立服务骨架验证

状态：**EXIT GATE VERIFIED / FORMAL CLOSE DEFERRED**
更新时间：2026-08-11

Phase 3 的代码、自动化测试和独立运行退出条件已经验证。由于 Phase 2 的真实 IB Exit Gate 仍被外部 10197 竞争行情会话阻断，Phase 3 暂不标记为正式完成，也不提前提交；这样可以保持“前置阶段通过后再形成阶段提交”的交付顺序。

## 1. 已实现范围

### 独立服务约定

- 新增 `src/screeners` FastAPI factory、lifespan、settings、routes、service、repository 与后续阶段边界模块；
- 固定服务 key `screeners`、端口 `8116`、日志模块和目录 `logs/screeners_service/screeners_service.log`；
- 接入统一 request ID、JSON logging、7-day log rotation、Redis manager、MariaDB engine、service registrar 和 discovered service resolver；
- 注册 metadata 包含 `service_kind=local-screener`、`definition_schema=screener.definition.v1`、版本和 7-day trace retention；
- Broker Runner 与 Strategy Spec 都通过显式 URL/注册发现 resolver 获取，不直接引用 IB 或 vendor adapter；
- dependency readiness 使用有界 timeout，缺失时 liveness 保持 200，readiness 返回稳定依赖 code。

### 数据库与保留策略

- `data/algo_trader.sql` 增加 14 张正式 `screeners_*` 表、外键、唯一键、查询索引和 Catalog FULLTEXT 索引；
- repository 启动时不执行 `CREATE/ALTER`，readiness 通过 `information_schema` 验证 14 张表完整存在；
- 7-day cleanup 只删除过期 run stage 和逐 symbol 详细 trace，不删除 definition、revision、run summary、candidate、event 或 action；
- retention 提供 dry-run 计划接口，时间统一使用 UTC。

### 运行、容器与 public 排除

- `scripts/run/backend.sh screeners`、`main`、restart/status、watchdog targets、env 自动生成和独立日志路径已接线；
- private Compose 增加独立 image/container/healthcheck/dependencies/watchdog；
- private `run_local_compose.sh` 增加 root env 与 dedicated env 注入；
- `docker-compose.ghcr.yml`、public/ghcr Watchdog 均无 Screeners，negative test 固化这一边界。

## 2. 自动化验证

| 范围 | 结果 |
|---|---:|
| Phase 3 service/schema/settings tests | 11 passed |
| Ruff（`src/screeners`、tests、env generator） | passed |
| shell syntax (`backend.sh`、compose helper、start script) | passed |
| private Compose config | 包含 `screeners-service` |
| public GHCR Compose config | 不包含 `screeners-service` |
| Docker image build | passed |

自动化覆盖：依赖缺失 health/ready、完整依赖 ready、capabilities contract、retention dry-run/cleanup、stream sequence gap、14-table schema、无 runtime DDL、无 direct IB/vendor import、env empty-quote fallback、launcher/private wiring 和 public negative boundary。

## 3. MariaDB 实际 DDL 验证

先在隔离临时数据库执行正式 Screeners DDL：

```text
screeners tables = 14
catalog FULLTEXT index = 1
```

验证后已删除临时数据库。随后以 `CREATE TABLE IF NOT EXISTS` 将同一 additive schema 应用到本地开发库，未修改已有业务表或数据；repository 的真实 schema readiness 通过。

## 4. 独立运行 Exit Gate

使用新建 private image 和精确 launcher 命令分别验证。最终精确入口为：

```text
./scripts/run/backend.sh --no-reload screeners
```

实际结果：

```text
GET /healthz       200
GET /readyz        200
database           ready
redis              ready
serviceRegistry    ready
brokerRunner       ready
strategySpec       ready
GET /capabilities  200
```

Redis registry 中的 `screeners` URL、版本、service kind、definition schema 和 retention metadata 均正确。日志文件非空并记录 lifecycle 初始化；进程停止后 registry field 被正常移除。所有临时验证容器和临时 env 已清理。

## 5. 当前边界

Phase 3 没有实现 Definition CRUD、Catalog 同步、compiler、preview 或 realtime runtime；这些仍属于后续 Phase。`compiler.py` 和相关模块只提供安全的未就绪边界，不能误启动功能。

Phase 3 的正式完成标记与 commit 等待 Phase 2 Live Exit Gate 通过，避免形成依赖未提交 contract 的倒序提交。
