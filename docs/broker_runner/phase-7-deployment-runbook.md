# Phase 7 Public 多 Adapter 安装部署 Runbook

## 1. 适用范围与安全边界

本 Runbook 适用于 ATI Local Runtime Public 安装包的 `sim`、`ibkr_paper`、
`alpaca_paper` 多 profile 安装与升级。

- `sim` 永久启用；
- 只支持 IBKR Paper 和 Alpaca Paper，不支持 Live endpoint；
- IBKR 继续使用 `core` provider；
- installer 不写 Redis active selection，不删除数据卷、订单、持仓、日志或 license state；
- 首次整体启动可由 installer 调用 Compose，运行后的业务服务 restart 必须委托
  `service-watchdog`；
- adapter switch、行情 shadow、Paper order、GHCR push 和生产发布是单独批准动作。

## 2. 前置条件

1. 已推送同一 `ATI_IMAGE_TAG` 的 base 和 Public 服务镜像；
2. Docker Engine 和 Compose plugin 可用；
3. Public 安装目录未与其他运行栈使用相同固定容器名；
4. credential 已写入权限为 `0600` 或 `0400` 的单行普通文件；
5. Alpaca 使用 Paper key；IBKR 使用 Paper account；
6. 升级前备份 `.env`、`middle/.env` 和数据库数据，但不要删除现有 volume。

## 3. Public Broker Runner 插件安装合同

`broker-runner-service` 的 GHCR 发布镜像默认只包含 Sim Adapter。Public installer 根据用户
选择，将 IBKR Paper / Alpaca Paper 插件安装到持久化的 `data/broker-plugins/`，不修改官方
镜像，也不构建本地派生业务镜像。插件固定输入如下：

| Artifact | 固定值 |
| --- | --- |
| adapters commit | `69aaa90750f92e0d7d05c8eba21783fe57d5d681` |
| adapters archive SHA-256 | `e9481d3a411e5907d51204beeb85426cfb758c4587fc894c8661f8979d6b174e` |
| Alpaca adapter | `0.1.0` |
| alpaca-py wheel | `0.43.5` |
| alpaca-py wheel SHA-256 | `0b4cac9b743851310f19f6a9aa84f57ddf95ae75b601350395746a893f54a2da` |
| runtime wheel lock | `public/docker/alpaca-runtime-wheels.lock` |
| runtime wheels | `alpaca-py`、`pandas`、`pytz`、`requests`、`sseclient-py`、`urllib3`、`charset-normalizer` |
| SBOM | `/app/sbom/alpaca-paper.spdx.json` |

installer 根据 Docker Engine architecture 选择锁定的 `amd64` 或 `arm64` wheel。所有下载 URL、
版本和 SHA-256 均来自上述 lock。插件先安装到临时目录，通过 entry point 与 profile registry
验证后再原子切换到 `data/broker-plugins/`。业务容器仍使用
`ghcr.io/winglight/algo-trader/broker-runner-service:<tag>`。

构建使用 `--no-index --no-deps` 安装已校验 wheel，并使用
`--no-index --no-deps --no-build-isolation` 安装固定 commit 的 adapter source。安装后校验
`pip check`、真实 `StockHistoricalDataClient` / `TradingClient` import、distribution version、
entrypoint discovery、profile registry 和 SBOM 文件。只检查 package metadata 不足以证明运行时可用。

验证已安装插件：

```bash
docker run --rm --entrypoint python \
  -e PYTHONPATH=/plugins:/app/packages/ati-shared-sdk/src:/app/src \
  -v "$PWD/data/broker-plugins:/plugins:ro" \
  ghcr.io/winglight/algo-trader/broker-runner-service:latest \
  -c 'from importlib.metadata import version; assert version("alpaca-py") == "0.43.5"; assert version("algo-trader-broker-adapter-alpaca-paper") == "0.1.0"'
```

任一 archive/wheel checksum、entrypoint 或 SBOM 校验失败时 installer 必须在写入真实 env 前退出。

## 4. 交互式全新安装

```bash
./setup_and_run.sh
```

安装器依次收集基础密码、IBKR/Alpaca 是否启用、对应 credential、Alpaca data feed、初始
adapter 和最终确认。secret 输入不回显。初始 adapter 菜单只包含 enabled profiles。

安装完成后打开 `http://127.0.0.1:5173`，用户名为 `ati-guest`，密码为安装时输入的 Web
密码。

## 5. 非交互安装

准备 secret 文件：

```bash
chmod 600 /secure/ati/*
```

示例：

```bash
./setup_and_run.sh \
  --non-interactive \
  --enabled-adapters sim,ibkr_paper,alpaca_paper \
  --initial-adapter alpaca_paper \
  --alpaca-data-feed iex \
  --redis-password-file /secure/ati/redis \
  --mariadb-password-file /secure/ati/mariadb \
  --admin-password-file /secure/ati/web \
  --ibkr-username-file /secure/ati/ib-user \
  --ibkr-password-file /secure/ati/ib-password \
  --ibkr-vnc-password-file /secure/ati/ib-vnc \
  --alpaca-api-key-id-file /secure/ati/alpaca-key \
  --alpaca-secret-key-file /secure/ati/alpaca-secret
```

也可以通过 `ATI_*_FILE` 环境变量传入相同文件路径。不得把 credential value 放入命令行、
URL 或 README 示例。

使用一键下载脚本做非交互安装时，参数会原样转交给 `setup_and_run.sh`。更新非空目录还需
显式设置 `ATI_ALLOW_UPDATE=1`：

```bash
ATI_INSTALL_DIR=/opt/ati ATI_ALLOW_UPDATE=1 \
  bash scripts/install.sh --non-interactive ...
```

## 6. Dry-run

在上述命令末尾增加 `--dry-run`。Dry-run 会执行参数、secret file、Compose、settings、
profile registry 和临时插件目录内的 Adapter 完整性验证，但不提交 `.env`、不启动中间件或
业务容器。

## 7. 旧 Public 安装升级

交互式重跑 installer。旧字段只用于一次性映射：

- `BROKER_ADAPTER_MODE=sim` → enabled/default 为 `sim`；
- `BROKER_ADAPTER_MODE=ib` → enabled 为 `sim,ibkr_paper`，default 为 `ibkr_paper`。

写入新 registry 合同后，运行时使用 `BROKER_RUNNER_ENABLED_ADAPTERS` 和
`BROKER_RUNNER_DEFAULT_ADAPTER_ID`。旧字段不再参与运行时选择。

升级和重复运行必须满足：

- 空 secret 输入保留有效现值；
- 移除 profile 不清除其 credential；
- 新增 profile 必须补齐 credential；
- 不修改 Redis 中已有 active adapter；
- default 只在 Redis selection 不存在时生效。

## 8. IB Gateway 与 Alpaca credential

### IBKR Paper

使用 IBKR Paper 用户名/密码。`ibkr_paper` enabled 时，无论 initial 是 Sim、IBKR 还是
Alpaca，installer 都启动 `middle/docker-compose.yml` 的 `ib` profile。IB Gateway 的 2FA、
重登录和 VNC 状态应在首次连接时人工确认；不要把 VNC 端口暴露到公网。

### Alpaca Paper

只使用 Alpaca Paper key。adapter 内部固定 Paper mode，installer 不接受 endpoint URL。
credential 轮换时更新权限受控文件并重跑 installer；重跑不会自动切换 active adapter。

## 9. IEX 与 SIP

- `iex` 是默认值，适合没有 SIP entitlement 的 Paper 账号；
- `sip` 必须由用户显式选择，并需要账户具有相应 data entitlement；
- installer 只校验值为 `iex|sip`，不在线推断订阅等级；
- feed 配置失败不得自动回退到其他 feed 或 Sim。

## 10. 初始 adapter 与 active selection

`BROKER_RUNNER_DEFAULT_ADAPTER_ID` 是 Redis selection 缺失时的初始值。已有
`broker_runner:active_adapter_id` 时，installer 保留该 selection；修改 initial/default 不等于
切换当前 adapter。

安装后核对：

```bash
docker exec algo-trader-broker-runner python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8115/broker/profiles").read().decode())'
```

profile 顺序必须是 `sim,ibkr_paper,alpaca_paper` 的子序列，并与顶部栏 selector 一致。

## 11. UI 安全切换

顶部栏 selector 只允许选择 enabled、installed、configured 且非 active 的 profile。确认前检查：

- 没有阻止切换的持仓/订单；
- API、Orders、Strategy、Strategy Spec 的 switch gate 均启用；
- position override 保持 false；
- target validation 成功；
- 操作状态由 WebSocket 推送，不使用前端 polling。

adapter switch 和订单级 probe 必须单独批准。本 Runbook 的默认安装验证不点击确认切换。

## 12. 健康检查

```bash
docker exec algo-trader-broker-runner python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8115/healthz").read().decode())'
docker exec algo-trader-broker-runner python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8115/readyz").read().decode())'
docker exec algo-trader-broker-runner python -c \
  'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8115/broker/manifest").read().decode())'
```

同时验证主 API `/runtime/broker-adapters`、`/system/info` 和 UI selector。输出只能包含脱敏
profile，不得包含 key、secret、密码或 credential hash。

## 13. Watchdog 与固定 allowlist

Public watchdog allowlist 固定包含 backend、broker-runner、account、orders、market-data、risk、
strategy、simulation、strategy-spec 和 frontend。运行后不要直接调用 Docker API 重启业务容器。

单服务 restart 使用 watchdog action：

```bash
curl -X POST http://127.0.0.1:8110/watchdog/actions/services/broker-runner/restart \
  -H 'Content-Type: application/json' \
  -d '{"reason":"phase7_operator_restart","source":"operator"}'
```

IB Gateway start/stop/restart 使用 `/watchdog/actions/ib-gateway/{action}`。

## 14. 安装失败与回滚

installer 在同目录创建 mode `0600` 的候选 env，通过校验后才替换真实文件。提交后任一步骤失败：

1. 恢复执行前 `.env` 和 `middle/.env`；
2. 按旧 `SERVICE_WATCHDOG_IB_GATEWAY_ENABLED` 恢复或停止 IB Gateway profile；
3. 按旧应用 Compose 配置重新启动；
4. 保留 mode `0700` backup 目录供人工诊断；
5. 不删除 volume 或历史数据。

诊断时只比较 key 是否变化，不输出 secret value、长度、前后缀或 hash。

## 15. 停用与卸载

停用某个 adapter 时重跑 installer，将其从 enabled list 移除；credential 默认保留，便于以后恢复。
如需完全卸载应用，先停止服务并备份 `.env`、`middle/.env`、`data/` 和数据库 volume。不要使用
`docker compose down -v`，除非另行确认永久删除所有本地数据。

## 16. 单独批准项

以下动作不包含在默认 Phase 7 安装验证内：

- GHCR image push、Public/adapters remote push、package/release；
- 生产机器安装；
- 非 active adapter 真实 credential probe；
- Alpaca/IBKR 行情 shadow；
- Sim↔IBKR 或 Sim↔Alpaca 实际切换；
- Paper order、cancel order、position mutation；
- IBKR package provider 激活或任何 Live broker endpoint。
