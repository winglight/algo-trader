# Algo Trader Agent 说明

本仓库是本地交易系统，不是直接承载在线生产环境的 Cloud 项目。

## 本地运行与调试

- 交易系统与 Cloud 的服务和前端均在容器中运行，由各自 Compose 管理；调试时也不在宿主机直接启动运行服务。
- Local 使用 `docker/docker-compose.yml`，期权功能使用 `options` profile；Cloud 使用其仓库的 `docker/docker-compose.cloud-local.yml`。
- `restart` 不会更新镜像依赖或容器配置。依赖、网络、健康检查等变化后，先构建镜像并通过 `up` 重新创建受影响容器，再检查原主流程。

## Git 工作流

- 普通修改直接在当前默认分支完成，不要求新建功能分支。
- 不要求执行“功能分支 → 合并 `main` → 生产发布”的 Cloud 工作流。
- 完成修改后按任务范围验证即可；只有用户明确要求时才提交、推送、合并或发布。
- `cloud/` 是独立 Git 仓库，只有该仓库需要遵循其 `AGENTS.md` 中的生产分支、人工确认和发布约束。
- 本规则同样适用于本仓库内的独立前端仓库 `frontend/`。

## 服务导入边界

- 独立服务之间通过 HTTP/消息接口交互，不得导入对方的实现代码。
- 共用枚举、协议、算法和工具放在同级 `ati-shared-sdk/src/ati_shared_sdk/common/`，不得通过 Docker COPY 其他服务目录来补齐依赖。
- 原路径的兼容导入仅供迁移使用；新消费者直接引用 SDK common。
- 涉及服务依赖或镜像源码布局的修改，执行 `python3 scripts/deploy/check_service_imports.py` 和 `python -m pytest tests/test_service_import_boundaries.py`。

## 单一策略运行时约束

Studio Backtest/Simulation、Report、Trading 的节点、特征、状态机、Risk、EE 必须复用 ati-shared-sdk 同一实现。服务适配仅负责输入上下文、执行/成交与持久化，不得复制策略算法；Report 能力判断应与共享语义和 adapter 可提供的上下文相交。状态回放应冻结明确源起点或恢复同源 checkpoint，不能每天滑动 warmup 重置状态。新增支持需真实原图、因果前缀、跨日/分片和直接消费者验证；源码共享与已部署 SDK 版本一致性分别报告。
