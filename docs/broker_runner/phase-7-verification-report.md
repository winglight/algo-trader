# Phase 7 Public 多 Adapter 安装部署验证报告

> 日期：2026-07-16
> 验证版本：Public images `0.1.1` / `latest`
> 结果：`BLOCKED_AT_PREFLIGHT`
> 范围：Public 安装器、Compose 合同、Broker Runner 镜像、Frontend 镜像

## 1. 结论

本次未进入 Public 容器启动和 credential probe。

原因不是运行环境或凭据缺失，而是待验证的 Public `0.1.1` 发布物仍为 Phase 7 之前的单 adapter 安装合同。直接运行安装器只会安装 `sim|ib` 单选版本，无法产生或验证 `sim`、`ibkr_paper`、`alpaca_paper` 多 profile 部署。

继续安装会得到与 Phase 7 验收目标不一致的系统，因此按 fail-closed 原则在预检阶段停止。

## 2. 已确认前置条件

- Docker daemon 可用，Server Version 为 `29.1.3`。
- Docker Compose 可用，版本为 `v5.0.1`。
- GHCR 中存在 2026-07-16 发布的 Public `0.1.1` / `latest` 镜像。
- Broker Runner 和 Frontend 镜像均包含 `linux/amd64`、`linux/arm64` manifest。
- 本地 `config/broker_runner_service.env` 中存在 IBKR 与 Alpaca 配置字段；验证过程中未输出 credential 明文。

镜像摘要：

- Broker Runner `0.1.1`：`sha256:0259e3dc39f24fabf0cf5001670cd62bab8adcf00ea6620f6d2ea5a2e25a6d96`
- Frontend `0.1.1`：`sha256:7a89ae93d6f22bbf44844c574c7fc0714a0bf4e43ac2734974975ed94d5ad5a7`

## 3. 阻塞证据

### 3.1 Installer 仍为旧单 adapter 合同

`public/setup_and_run.sh`：

- 仍通过 `BROKER_ADAPTER_MODE=sim|ib` 选择单一 adapter；
- 不支持 `--non-interactive`；
- 不支持 `--enabled-adapters`、`--initial-adapter`、`--alpaca-data-feed`；
- 不支持 IBKR/Alpaca secret-file 参数；
- 直接逐项修改真实 `.env`，没有候选文件、原子提交和失败回滚；
- 没有 Alpaca prompt、配置或校验。

### 3.2 Public Compose 未注入 Phase 7 合同

`public/docker-compose.yml`：

- Broker Runner 仍只接收 `BROKER_RUNNER_ADAPTER_ENTRYPOINT`；
- 未注入 `BROKER_RUNNER_PROFILE_REGISTRY_ENABLED`；
- 未注入 `BROKER_RUNNER_ENABLED_ADAPTERS`；
- 未注入 `BROKER_RUNNER_DEFAULT_ADAPTER_ID`；
- 未注入 Alpaca credential/runtime settings；
- API、Orders、Strategy、Strategy Spec 未显式注入完整 switch/asset gate；
- Frontend 仅设置 API/WS runtime 变量，无法改变 Vite build-time selector flag。

`docker compose -f public/docker-compose.yml config --no-interpolate` 可成功解析，但解析结果确认仍是上述旧合同。

### 3.3 Broker Runner `0.1.1` 未按 Phase 7 target 构建

`docker/Dockerfile.broker_runner`：

- 只有 Phase 4 `alpaca-paper` 验证 target；
- 默认最终 target 仍为 `runtime`，其基础为 `broker-runner-base`；
- `runtime` 不安装 Alpaca adapter wheel 或 `alpaca-py`；
- 不存在 `public-multi-adapter` target；
- 不安装 IBKR package wheel。

`scripts/deploy/build_and_push_public_images.sh`：

- 对 Broker Runner 没有传入 `--target public-multi-adapter`；
- 没有构建/校验完整 adapter wheelhouse；
- 没有执行要求的 checksum/SBOM fail-closed 验证；
- Frontend 没有传入 `VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true`。

发布时使用的上述脚本和 Dockerfile 与当前 HEAD 内容 SHA-256 完全一致：

- build script：`833a56e20a7454c22beece53df4b1e79e6b6c304367d5d38f399a31fe6c4b968`
- Broker Runner Dockerfile：`1829268c7eeda152900a23006867b47b2c3f6d8f9738407ed96a8413f85eac94`

因此 `0.1.1` Broker Runner 不是 Phase 7 多 adapter image。

### 3.4 Frontend `0.1.1` selector 未启用

`docker/Dockerfile.frontend` 未声明或传递
`VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED` build arg。

对已发布 Frontend `0.1.1` 静态产物进行只读检查，没有找到
`runtime/broker-adapters`、`broker-adapter-switch` 或 `Broker Adapter`
相关字符串，符合默认 false 构建后 selector 被裁剪的表现。

## 4. 已通过检查

- 修改范围内 shell 文件 `bash -n` 通过；
- Public Compose 基础语法解析通过；
- GHCR `0.1.1` 多架构 manifest 存在；
- 本地 IBKR/Alpaca 配置来源存在，后续安装可以按要求复用；
- 验证输出未包含 IBKR/Alpaca credential 明文；
- 未执行真实 Alpaca credential probe、行情 shadow、Paper order；
- 未启动、停止或重启当前交易环境；
- 未修改 Redis active adapter selection；
- 未修改或删除现有数据卷。

## 5. 未执行项

以下项目因发布物不满足 Phase 7 前置合同而未执行：

- 八组隔离安装正向矩阵；
- secret-file 负向矩阵；
- installer 原子提交、重复运行和 rollback；
- Public 容器启动；
- `/healthz`、`/readyz`、`/broker/manifest`；
- `/broker/profiles` 或 `/runtime/broker-adapters`；
- UI selector 顺序与后端 profile 一致性；
- IB Gateway profile 启动验证；
- Alpaca Paper configured/active identity 验证；
- Sim、IBKR、Alpaca 受控切换验证。

## 6. 解除阻塞条件

需要先完成并重新发布以下 Phase 7 产物：

1. 实现多 adapter 交互/非交互 installer、secret-file、原子配置和 rollback；
2. 更新 Public `.env.example`、`middle/.env.example` 和 Compose 注入合同；
3. 增加并使用 Broker Runner `public-multi-adapter` target；
4. 固定并校验 SDK、IBKR、Alpaca wheels、checksum 和 SBOM；
5. Public Frontend 构建显式传入 selector flag `true`；
6. 重新构建并推送新的 Public 镜像版本；
7. 将对应 Public installer/Compose 版本提交到 Public 仓库。

完成后应从隔离目录执行安装矩阵，再进入真实 Public 安装和运行时验证。
