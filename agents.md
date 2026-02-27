# Agent 运行说明

- 后台运行环境：`conda activate py311`
- 默认运行方式：本地运行
- 后台启动方法：`./scripts/run/backend.sh restart`
- 前端启动方法：`./scripts/run/frontend.sh dev`
- Redis 连接：请从 `.env` 的 `REDIS_URL` 提取 `host`、`port`、`password`，再执行：`redis-cli -h <host> -p <port> -a <password>`
- 日志目录：`logs`
- 环境变量文件：`.env`

## 代码目录与依赖约定

- 通用模块：`src/common`（跨服务共享的配置、协议、工具与基础实现）
- 主程序：`src/server`（API 网关、聚合与 WebSocket 推送）
- 服务目录：`src/<service>`（如 `src/market_data`、`src/orders`、`src/risk_service`、`src/strategy_service`）
- 通用集成模块：`src/app_logging`、`src/config`、`src/data_layer`、`src/database`、`src/queue_manager`、`src/redis_client`、`src/parquet_io`、`src/ib`
- 依赖规则：主程序与各服务仅依赖通用模块；主程序与服务之间、服务之间禁止直接代码依赖

## 后端服务与端口

- `api`：`8000`
- `account`：`8100`
- `orders`：`8101`
- `market_data`：`8102`
- `risk`：`8103`
- `strategy`：`8104`
- `optimizer`：`8105`
- `ai_model_ops`：`8106`
- `news`：`8107`
- `backtest`：`8108`

来源：端口默认值见 `scripts/run/backend.sh` 中的映射（例如 `scripts/run/backend.sh:138-151`）。

## 后台脚本用法

- 启动核心服务：`./scripts/run/backend.sh main --reload`
- 启动常用服务：`./scripts/run/backend.sh start --reload`
- 重启：`./scripts/run/backend.sh restart`
- 单服务重启：`./scripts/run/backend.sh restart strategy`（仅重启策略服务）
- 停止：`./scripts/run/backend.sh stop`
- 单服务前台运行：`./scripts/run/backend.sh orders`、`./scripts/run/backend.sh api`
- 单服务状态检查：`./scripts/run/backend.sh orders status`
- 自动重载：默认启用；关闭用 `--no-reload`（见 `scripts/run/backend.sh:27-29`）。
- 服务对应模块：例如 `orders → src.orders.application:create_app`（见 `scripts/run/backend.sh:122-136`）。

环境文件加载策略：

- 基础环境文件优先级：`BACKEND_BASE_ENV` → `.env` → `.env.example`（见 `scripts/run/backend.sh:231-253`）。
- 各服务专属环境文件位置：`config/<service>.env`（如 `config/orders_service.env`；见 `scripts/run/backend.sh:170-183`）。
- 若缺失，会自动生成示例：`scripts/generate_<service>_env.py`（见 `scripts/run/backend.sh:559-585`）。

## 前端脚本用法

- 开发启动：`./scripts/run/frontend.sh dev`（默认端口 `5173`，可用 `PORT` 变量覆盖；见 `scripts/run/frontend.sh:65-68`）。
- 预览生产包：`./scripts/run/frontend.sh preview`（默认端口 `4173`，用 `PREVIEW_PORT` 覆盖；见 `scripts/run/frontend.sh:73-75`）。
- 构建与检查：`./scripts/run/frontend.sh build`、`./scripts/run/frontend.sh lint`、`./scripts/run/frontend.sh check`。

## 环境变量与安全

- 建议将 Redis/MariaDB 等敏感信息写入 `.env` 或 `config/*.env`，避免在文档中明文展示。
- 统一 Redis 连接示例：
  - `.env` 中设置：`REDIS_URL=redis://:<password>@<host>:<port>/0`（见 `.env.example:33-35`）。
  - CLI 使用：先解析 `REDIS_URL`，再执行：`redis-cli -h <host> -p <port> -a <password>`。
  - 若 `.env` 未配置，请参考 `.env.example` 复制为 `.env` 并按需修改。
- 其他关键变量参考根目录 `.env.example`（日志、认证、数据库、特性开关等）。
- 服务重启托管：在 `.env` 配置 `APP_MANAGED_SERVICES`（示例见 `.env.example`），启用 `POST /services/strategy/restart` 能重启策略服务。

## 日志与运行信息

- 日志目录：`logs`（见 `.env.example:16-19`）。
- 后台进程 PID 文件：`logs/backend.pids`（见 `scripts/run/backend.sh:81`）。

## 健康检查与接口文档

- 所有服务启动后通常提供 `docs/redoc/openapi`（例如 `http://localhost:8000/docs`）。
- 示例健康检查：`GET http://localhost:8102/healthz`（见 `src/market_data/routes/system.py:12-31`）。

## Orders 刷新异常排查

- 症状：点击订单页面“刷新”出现 `orders.sync.degraded`，但订单服务实际运行。
- 排查步骤：
  - 校验环境变量 `ORDERS_SERVICE_URL` 设置为 `http://localhost:8101`（可在 `.env` 或 `config/orders_service.env` 中设置）。
  - 若启用服务发现，确保 `REDIS_URL` 正确且注册键 `services:registry` 中存在 `orders` 服务，地址可达。
  - 如服务发现不可靠，可设置 `SERVICE_DISCOVERY_ENABLED=0` 强制使用环境变量地址。
  - 通过以下接口验证联通性：
    - `GET http://localhost:8101/healthz`
    - `GET http://localhost:8000/orders`
    - `POST http://localhost:8000/orders/sync`

## 测试与校验

- 后端测试：在根目录执行 `pytest`（依赖 `pytest.ini` 与 `pyproject.toml`）。
- 前端检查：`/scripts/run/frontend.sh check`（包含 `lint` 与构建）。

## 市场数据与Candle约定

- 市场数据服务只订阅并持久化以下K线周期：`1m`、`1h`、`1d`、`1w`、`1M`、`1y`。
- K线 pub/sub 主题格式：`market.bar-<SYMBOL>-<INTERVAL>`（例如 `market.bar-MNQ-1m`、`market.bar-MNQ-1h`、`market.bar-MNQ-1d`）。
- K线 payload 必须包含 `timeframe`/`interval` 字段；`bar` 或 `bars[]` 条目内也需要携带 `timeframe`/`interval`，确保策略端无需兜底即可判定周期。
- Candle 策略只订阅上述基础周期；当策略需要 `5m` 等非基础周期时，Candle 基类用 `1m` 数据聚合生成目标周期并分发给策略。
- Candle 策略允许订阅多个目标周期（不超过 10 个），通过 `intervals` 参数声明；基类负责计算源周期订阅并按周期聚合推送。
- 历史查询与回放/backfill 统一使用基础周期；若请求为 `5m` 等非基础周期，自动映射到 `1m` 源数据后再聚合。

## 容器化运行（可选）

- 组合启动：`./scripts/run/run_local_compose.sh` 或使用 `docker/docker-compose.yml`。

<!-- gitnexus:start -->
# GitNexus MCP

This project is indexed by GitNexus as **algo-trader** (13542 symbols, 37726 relationships, 300 execution flows).

GitNexus provides a knowledge graph over this codebase — call chains, blast radius, execution flows, and semantic search.

## Always Start Here

For any task involving code understanding, debugging, impact analysis, or refactoring, you must:

1. **Read `gitnexus://repo/{name}/context`** — codebase overview + check index freshness
2. **Match your task to a skill below** and **read that skill file**
3. **Follow the skill's workflow and checklist**

> If step 1 warns the index is stale, run `npx gitnexus analyze` in the terminal first.

## Skills

| Task | Read this skill file |
|------|---------------------|
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus/exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus/impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus/debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus/refactoring/SKILL.md` |

## Tools Reference

| Tool | What it gives you |
|------|-------------------|
| `query` | Process-grouped code intelligence — execution flows related to a concept |
| `context` | 360-degree symbol view — categorized refs, processes it participates in |
| `impact` | Symbol blast radius — what breaks at depth 1/2/3 with confidence |
| `detect_changes` | Git-diff impact — what do your current changes affect |
| `rename` | Multi-file coordinated rename with confidence-tagged edits |
| `cypher` | Raw graph queries (read `gitnexus://repo/{name}/schema` first) |
| `list_repos` | Discover indexed repos |

## Resources Reference

Lightweight reads (~100-500 tokens) for navigation:

| Resource | Content |
|----------|---------|
| `gitnexus://repo/{name}/context` | Stats, staleness check |
| `gitnexus://repo/{name}/clusters` | All functional areas with cohesion scores |
| `gitnexus://repo/{name}/cluster/{clusterName}` | Area members |
| `gitnexus://repo/{name}/processes` | All execution flows |
| `gitnexus://repo/{name}/process/{processName}` | Step-by-step trace |
| `gitnexus://repo/{name}/schema` | Graph schema for Cypher |

## Graph Schema

**Nodes:** File, Function, Class, Interface, Method, Community, Process
**Edges (via CodeRelation.type):** CALLS, IMPORTS, EXTENDS, IMPLEMENTS, DEFINES, MEMBER_OF, STEP_IN_PROCESS

```cypher
MATCH (caller)-[:CodeRelation {type: 'CALLS'}]->(f:Function {name: "myFunc"})
RETURN caller.name, caller.filePath
```

<!-- gitnexus:end -->
