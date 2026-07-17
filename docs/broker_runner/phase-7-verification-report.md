# Phase 7 Public 多 Adapter 安装部署验证报告

> 日期：2026-07-17
>
> 验证方式：隔离 Public Compose、真实 Alpaca Paper 连接、浏览器 UI 验证
>
> 结果：`PASS_WITHOUT_SWITCH_OR_ORDER_PROBE`

## 1. 结论

Phase 7 installer 已实现并完成安装逻辑、失败回滚、真实 Public 启动、Alpaca Paper
manifest/profile、登录和顶部栏 selector 验证。

本次发现并修复了两个 Public 发布链路问题：

1. Public 前端错误继承 `frontend/.env` 的匿名访问开关，而后端由 installer 关闭匿名访问，
   导致访客 token 收到 401 后在首页与登录页之间循环；
2. selector 已在 Phase 6 实现，但 Public Nginx 没有代理 `/runtime/*`，导致
   `/runtime/broker-adapters` 返回 SPA HTML，selector 只能显示不可交互的 fallback badge。

安装验证还发现首版本地派生镜像只验证了 distribution metadata 和 entrypoint，没有证明 Alpaca
客户端能被真实 import。Broker Runner 启动后因缺少 `pandas` 返回 `/readyz` 503。installer 现按
architecture 安装七个固定 checksum 的 runtime wheels，并在 build 与 smoke 阶段真实 import
Alpaca historical/trading clients；重新部署后 `/readyz` 恢复 ready。

修复后，登录页连续观察保持稳定，登录成功后会话稳定，顶部栏 selector 可交互并列出：

- `Sim Adapter / SIMULATED / 可切换`；
- `Alpaca Paper Adapter / PAPER / 当前使用`。

本次未执行 adapter switch、Paper order、cancel order 或 position mutation。

## 2. Installer 实现

`public/setup_and_run.sh` 现支持：

- 交互式 profile 选择；
- `--non-interactive`；
- `--enabled-adapters`、`--initial-adapter`、`--alpaca-data-feed`；
- IBKR、Alpaca 和基础设施 credential 的 `--*-file` 输入；
- 明文 credential 参数拒绝；
- mode `0600/0400` secret-file 校验；
- mode `0600` 候选 env、Compose/registry 校验、原子提交和失败回滚；
- `--dry-run`；
- 保留 Redis active selection；
- 仅当选择 Alpaca 时构建本地派生 Broker Runner image。

Alpaca 安装源固定为 adapter 仓库 commit
`69aaa90750f92e0d7d05c8eba21783fe57d5d681`，下载 archive 校验 SHA-256
`e9481d3a411e5907d51204beeb85426cfb758c4587fc894c8661f8979d6b174e`，派生镜像固定安装
`alpaca-py==0.43.5` 和该 commit 的 `alpaca-paper` package，并校验
`algo_trader.broker_adapters/alpaca_paper` entrypoint。runtime wheel lock 同时固定 `pandas`、`pytz`、
`requests`、`sseclient-py`、`urllib3` 和 `charset-normalizer`；构建执行 checksum、`pip check`、
真实 Alpaca client import 与 SPDX SBOM 校验。

## 3. 自动化安装矩阵

使用临时目录和 fake Docker/Compose 执行全部八个正向组合，均返回 0：

| Enabled | Initial | 结果 |
| --- | --- | --- |
| sim | sim | PASS |
| sim,ibkr_paper | sim | PASS |
| sim,ibkr_paper | ibkr_paper | PASS |
| sim,alpaca_paper | sim | PASS |
| sim,alpaca_paper | alpaca_paper | PASS |
| sim,ibkr_paper,alpaca_paper | sim | PASS |
| sim,ibkr_paper,alpaca_paper | ibkr_paper | PASS |
| sim,ibkr_paper,alpaca_paper | alpaca_paper | PASS |

负向验证均按预期非零退出：

- duplicate profile；
- unknown profile；
- initial adapter 不在 enabled list；
- 缺失 Alpaca credential；
- 非法 Alpaca feed；
- 明文 credential 参数；
- secret file 权限过宽；
- secret file 为空、含多行、缺失或为 symlink；
- Compose、entrypoint、archive/wheel checksum 任一校验失败；
- Live endpoint 参数。

其他安装语义：

- 人工取消不修改配置：PASS；
- 重复安装新增/移除 profile：PASS；
- legacy IB 配置升级：PASS；
- 最终 Compose 返回 42 时恢复执行前 root env、middle env 和 IB profile：PASS；
- 一键安装 wrapper 参数转交和非交互更新保护：PASS；
- credential 不出现在摘要输出：PASS；
- shell syntax、Compose config、`git diff --check`：PASS。

## 4. 真实 Alpaca Public 安装

为避免碰撞现有环境，验证栈使用独立配置：

- Compose project：`ati_phase7`；
- network：`ati-phase7-stack`；
- subnet：`172.29.0.0/16`；
- frontend：`127.0.0.1:15173`；
- watchdog：`127.0.0.1:18110`；
- 独立 Redis/MariaDB volumes；
- enabled：`sim,alpaca_paper`；
- initial：`alpaca_paper`；
- Alpaca feed：`iex`；
- IB Gateway：未启动。

IB/Alpaca 配置来自 `config/broker_runner_service.env`；报告和命令输出均未记录 credential 值。

真实运行结果：

- Broker Runner `/healthz`：`ok`；
- Broker Runner `/readyz`：`ready=true`、`connected=true`、active=`alpaca_paper`；
- `/broker/manifest`：Alpaca Paper `0.1.0`、`PAPER`、`paperOnly=true`、feed=`iex`；
- capability：支持 `STK/ETF`，不支持 futures；
- `/broker/profiles`：registry mode true，顺序为 `sim`、`alpaca_paper`，两者均 installed/configured；
- 主 API `/runtime/broker-adapters`：HTTP 200，active/profile 与 Broker Runner 一致；
- `/system/info`：active adapter 为 Alpaca Paper；
- Account 服务成功读取 Alpaca Paper account/position 数据；
- 应用容器和 WebSocket 正常运行。

同一隔离目录还分别执行了以下真实配置 dry-run，均通过且没有提交 env 或改变容器：

- `sim,ibkr_paper`，initial=`ibkr_paper`，IB Gateway enabled；
- `sim,ibkr_paper,alpaca_paper`，initial=`alpaca_paper`，Alpaca feed=`iex`。

API、Orders、Strategy 与 Strategy Spec 的 switch gate 均为 true，position override 为 false，
Alpaca asset gate 为 true。日志、文档和 Public 文件按本次 mode `0600` secret 值做内存匹配扫描，
命中数为 0。

## 5. 登录循环修复验证

根因是 Vite build-time 配置不一致：

- `frontend/.env`：`VITE_ALLOW_ANONYMOUS_ACCESS=true`；
- installer 后端配置：`ALLOW_ANONYMOUS_ACCESS=false`。

Public 构建现在显式传入 `VITE_ALLOW_ANONYMOUS_ACCESS=false`，同时 Public env 模板和
installer 候选配置也固定为 false。普通镜像仍可通过 build arg 明确选择其他值。

浏览器验证：

1. 未登录访问 `/` 后稳定停留 `/login`，不再出现首页/登录页循环；
2. 使用隔离验证账号登录成功并进入 `/`；
3. 最终回归再次打开 `/`，页面持续停留根路径，WebSocket 为已连接；
4. 账户、顶部栏和 selector 均保持认证状态，没有被重定向回登录页。

## 6. Selector 发布链路验证

Public 前端 production build 显式启用
`VITE_BROKER_ADAPTER_SWITCH_UI_ENABLED=true`。Nginx 公共 API 代理增加 `/runtime/*`，使
前端可访问 Phase 5/6 control plane。

真实浏览器结果：

- 顶部栏显示 `Alpaca Paper Adapter / PAPER / 已连接`；
- 控件角色为 button，不再是 fallback badge；
- 展开后出现 `可用 Broker Adapter` listbox；
- `Sim Adapter` 标记为可切换；
- `Alpaca Paper Adapter` 标记为当前使用；
- 未点击 Sim option，因此没有触发 switch state machine。

## 7. 测试结果

```text
pytest -q public/tests/test_phase7_installer.py tests/test_public_frontend_nginx_proxy.py
34 passed in 84.16s

npm run test:broker-runtime
brokerRuntimeApi tests passed
brokerRuntimeEvents tests passed
brokerRuntimeSlice tests passed
BrokerAdapterSelector behavior tests passed

bash -n installer/deploy scripts
PASS

SPDX JSON + runtime wheel lock validation
PASS (8 lock rows; per architecture installs 7 wheels)
```

真实构建镜像：

- `ati-local/broker-runner:latest-alpaca-69aaa90750f9`；
- `ati-local/frontend:phase7-auth-fix`。

## 8. 未执行与发布边界

- 未执行 adapter switch；
- 未下单、撤单或修改持仓；
- 未启动 IB Gateway；
- IB profile 仅完成使用真实配置的 installer dry-run，未做 Gateway 2FA/连接 probe；
- 未推送新 GHCR image；
- 未提交或推送 git；
- 未删除现有业务数据卷；
- 真实隔离验证栈当前保留，便于人工复核 `http://127.0.0.1:15173`。

因此本次结论为：Phase 7 Public installer 和 Alpaca Paper 初始激活安装验证通过；登录循环与
selector 发布链路缺口已修复。adapter 热切换和订单级 probe 仍属于单独批准的验证范围。
