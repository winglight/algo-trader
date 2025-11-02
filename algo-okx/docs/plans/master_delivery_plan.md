# OKX 算法交易系统整体开发计划

## 项目目标
- 基于现有仓库的架构、模块和工具，在 `algo-okx` 目录下构建可独立运行的 OKX 算法交易系统。
- 覆盖主程序（后端/前端）、Account、Market Data、Orders、Risk、Strategy 等核心服务，并迁移公共依赖、脚本、配置、文档、测试、CI/CD 流水线。
- 确保目录整体迁移到新环境后，可通过 Docker Compose/Kubernetes 一键部署，满足现货与永续合约交易、手动与策略交易需求。

## 目录与组件规划
```
algo-okx/
├── config/
│   ├── settings.py
│   ├── logging.yaml
│   ├── *.env.example
│   └── risk_rules.yaml
├── data/
│   ├── account/
│   ├── market_data/
│   ├── orders/
│   └── backtests/
├── docs/
│   ├── plans/
│   ├── manuals/
│   ├── monitoring/
│   └── api/
├── docker/
├── frontend/
├── packages/
├── pipelines/
├── requirements/
├── scripts/
├── src/
│   ├── core/
│   └── services/
├── tests/
└── docker-compose.yml
```

## 开发阶段与里程碑
1. **准备阶段（M1）**
   - 生成项目骨架：复制根级别 `README.md`, `pyproject.toml`, `requirements.txt`, `pytest.ini`, `_env_shared.py`，调整为 OKX 版本。
   - 在 `algo-okx/requirements/` 下拆分服务依赖（core, account, market, orders, risk, strategy, frontend）。
   - 创建 Docker Compose、K8s manifest（若原项目存在），更新服务名称与依赖。
   - 建立公共包目录 `algo-okx/packages`：包含 `auth`, `security`, `service_registry`, `message_bus`, `notifier`, `okx_client`, `utils` 等。
   - 准备共享脚本：`scripts/bootstrap.sh`, `scripts/setup_env.sh`, `scripts/checks.sh`。
2. **主程序后端交付（M2）**
   - 按 `core_backend_plan.md` 完成网关迁移、OKX 客户端、服务发现、WebSocket 中枢。
   - 更新文档：`docs/manuals/core_api.md`, `docs/api/openapi.json`。
   - 配置 CI：`pipelines/core.yml` 执行 lint、测试、镜像构建。
3. **主程序前端交付（M3）**
   - 按 `core_frontend_plan.md` 迁移 SPA。
   - 更新 `frontend` 构建脚本、Dockerfile、CD 流程。
   - 完成联调手册、UI 截图、组件测试。
4. **微服务交付（M4-M8）**
   - Account、Market Data、Orders、Risk、Strategy 依次实现，完成代码、配置、脚本、测试、监控。
   - 每个服务交付时更新 `docs/manuals/*`, `docs/api/*`, `pipelines/*.yml`。
   - 在 `docker-compose.yml` 中加入对应服务并调通依赖。
5. **公共能力与脚本补齐（穿插进行）**
   - 数据目录初始化：`scripts/init_data_dirs.sh`。
   - 日志/监控：`docs/monitoring/*.json`, Prometheus/Grafana 配置。
   - 通知与报警：配置 `packages/notifier` 与 `config/notifier.env.example`。
   - 部署文档：`docs/manuals/deployment_guide.md`, `docs/manuals/k8s_guide.md`。
6. **测试与验证（M9）**
   - 单元测试覆盖率 >= 原项目水平，整合测试脚本 `tests/integration`。
   - 端到端测试：手动下单、策略执行、风控拦截、行情订阅、报表导出。
   - 性能/压力测试：`tests/performance` 与 `scripts/run_load_tests.sh`。
   - 安全测试：API 鉴权、权限、数据脱敏。
7. **发布与运维（M10）**
   - 打包 Docker 镜像并推送仓库。
   - 在 `docs/manuals/operations_runbook.md` 编写值班手册、故障处理流程。
   - 更新版本清单 `docs/VERSION.md`、发布说明 `docs/release_notes.md`。

## 配置与环境
- 环境变量统一存放于 `config/*.env.example`，并通过 `scripts/setup_env.sh` 生成实际 `.env`。
- 支持开发、测试、生产多环境；通过 `config/settings.py` 读取。
- 证书/密钥存放在 `secrets/`（不入库），提供生成脚本 `scripts/generate_keys.sh`。

## 文档体系
- 需求与架构：保留原 docx，补充 `docs/architecture/` markdown。
- 手册：部署、联调、运维、监控、QA。
- API：自动生成 OpenAPI/AsyncAPI 文档，放置 `docs/api/`。
- 变更记录：`docs/changelog/CHANGELOG.md`。

## 测试与质量
- Lint：`scripts/run_lint.sh`（Python, TypeScript）。
- 静态分析：`pipelines/static_analysis.yml` 运行 mypy, bandit, eslint。
- 单元测试：`pytest`, `jest`；集成测试使用 docker-compose 搭建依赖。
- 性能测试：`locust` 或 `k6` 脚本存放于 `tests/performance`。

## CI/CD 与部署
- GitHub Actions/GitLab CI 迁移：`pipelines/*.yml`。
- 阶段：`build` → `test` → `package` → `deploy` → `post-checks`。
- 部署目标：Docker Compose、Kubernetes（Helm Chart 位于 `deploy/helm/`）。
- 加入安全扫描（镜像、依赖）、密钥管理（Vault/KMS）。

## 验收标准
- `algo-okx` 目录可独立拉起所有服务与前端，完成 OKX 模拟盘的全流程交易。
- 所有计划文档的任务均已完成并记录在 `docs/plans/progress.md`。
- CI/CD 全绿，监控告警配置完备，文档齐全。
