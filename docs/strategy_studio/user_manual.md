# Strategy Studio 使用说明

## 1. 适用范围

当前版本的 Strategy Studio 已经打通以下闭环：

- 独立服务启动
- 主程序代理
- 前端页面入口
- 多策略列表与工作台配置保存
- options readiness 检查
- workflow 节点逐步执行
- 节点输入数据上下文展示
- 策略草稿生成
- 策略实例创建
- 绑定与上线
- 审计事件 / LLM 日志查看
- 测试信号发布
- market_data options chain 自动查询

当前版本还没有完全打通：

- 完整 options flow 原始字段自动采集
- 严格意义上的 52 周 IV Rank
- 多次运行历史回放

因此当前正确使用方式是：把它当成“真实依赖驱动的 Strategy Setup 工作台”。如果 `market_data` 或 LLM 不可用，节点会直接失败，并在页面上显示具体原因。

## 2. 环境准备

先生成服务 env：

```bash
python cloud/scripts/env/generate_service_env.py strategy_studio --overwrite
```

重点检查这些变量：

- `STRATEGY_STUDIO_MARKET_DATA_REQUEST_TIMEOUT`
- `STRATEGY_STUDIO_SIGNAL_CHANNEL`
- `REDIS_URL`
- `MARIADB_URL`

如果你使用 Docker Compose，容器内地址应指向容器网络，例如：

- `REDIS_URL=redis://redis:6379/0`
- `MARIADB_URL=mariadb://user:password@mariadb:3306/algo_trader`

如果你使用本地脚本，通常应指向：

- `REDIS_URL=redis://127.0.0.1:6379/0`
- `MARIADB_URL=mariadb://user:password@127.0.0.1:3306/algo_trader`

## 3. 启动方式

### 3.1 本地脚本

只启动 Strategy Studio：

```bash
./scripts/run/backend.sh restart strategy_studio
```

启动完整后端链路：

```bash
./scripts/run/backend.sh restart
```

### 3.2 Docker Compose

只启动 Strategy Studio 容器：

```bash
docker compose -f docker/docker-compose.yml up -d strategy-studio-service
```

如果要同时使用 audit / watchdog / strategy / market_data，建议直接启动整套后端容器。

## 4. 健康检查

直接访问服务：

```bash
curl -sS http://127.0.0.1:8112/healthz
```

通过主程序代理访问：

```bash
curl -sS http://127.0.0.1:8000/strategy-studio/workflow context
```

检查期权 readiness：

```bash
curl -sS http://127.0.0.1:8102/market/options/capabilities
curl -sS http://127.0.0.1:8112/strategy-studio/options/capability
```

## 5. 前端入口

前端开发服务启动后，打开：

- `http://127.0.0.1:5173/strategy-studio`

页面入口位于左侧导航 `Strategy Studio`。

当前页面改成了：

1. 左侧 `策略列表`
2. 右侧 `详情标签页`
3. 标签页包括：`策略配置 / 工作流 / 绑定上线 / 运行状态 / Prompt`

## 6. 标准使用流程

### 6.1 选择或新建 Studio 策略

左侧会显示 Strategy Studio 策略列表。

支持：

- 新建
- 删除
- 切换当前策略

切换后右侧详情标签页会恢复该策略最近保存的：

- 通用配置
- workflow nodes
- 绑定状态
- 最近一次 stage 输出
- 对应的 audit / llm 日志

### 6.2 保存工作台配置

在 `策略配置` 标签页中填写：

- `策略实例名`
- `Watchlist Symbols`
- `主分析周期`
- `执行周期`
- `计划持仓天数`
- `目标 DTE`
- `默认下单数量`
- `运行模式`

点击 `保存配置` 后，配置会写入：

- MariaDB 中的 Studio 配置表

### 6.3 配置并运行 Workflow 节点

在 `工作流` 标签页中：

- `选标的`
- `技术面筛选`
- `定价`
- `交易信号`

每个节点都支持：

- 选择节点
- 选择 Prompt 模板
- 编辑节点配置 JSON
- 点击“生成结果”
- 查看 `输入数据上下文`
- 查看 `节点输出`
- 查看错误文本

节点执行遵循统一模式：

- 先从 `market_data` 或节点配置中准备结构化数据
- 再把 `dataContext` 作为 prompt 上下文提供给 LLM
- 最后把结果写回 `stageRuns` 并提交 audit

对于后续策略，可以通过增删节点、调整顺序、替换 prompt 模板的方式复用同一套 setup workflow。

### 6.4 先看 Options Readiness

右侧会显示：

- `ready`
- `partial`
- `blocked`

解读方式：

- `ready`：可以继续做真实 options workflow 开发
- `partial`：合约能力存在，但 chain / Greeks 还没补齐
- `blocked`：连 market_data 基础接入都没完成

如果结果不是 `ready`，应优先修复 `market_data` 期权能力；当前页面会直接显示节点失败原因，不再使用降级数据继续执行。

### 6.5 Publish 标签页操作顺序

`Publish` 标签页现在按真实依赖顺序组织，建议严格按下面顺序操作：

1. 确认当前 workflow 的 `publishable=true`
2. 确认 workflow 已配置主 `symbol`
3. 绑定一个 `strategy_service` 中的执行策略
4. 发布当前 Workflow Spec 到运行时
5. 启动已绑定策略
6. 查看发布记录与最近运行摘要

这里有三个容易混淆的概念，必须分开理解：

- `绑定策略`：只是把当前 workflow 关联到一个执行策略记录，本身不会启动策略。
- `发布 Workflow Spec`：把当前 workflow 转成运行时 `Strategy Spec` 并发到部署 topic，供运行时加载最新配置。
- `启动已绑定策略`：调用 `strategy_service` 的 start/stop，控制的是策略实例是否真的开始接收并执行链路。

另外两个页面状态也要分开理解：

- `工作流编辑状态`：表示当前 workflow 在 Studio 里的编辑生命周期，例如草稿、启用、归档。
- `策略关联状态`：表示当前 workflow 是否已经绑定到某个策略实例，以及该实例是否已启动。

因此，“已绑定”不等于“已启动”，也不等于“最新 Spec 已发布”。

### 6.6 生成策略草稿 / 创建并绑定

当 workflow 还没有绑定策略时，可以用两种方式完成绑定：

- `预览策略草稿`
- `创建新策略并绑定`
- `绑定所选现有策略`

它们的关系是：

- `预览策略草稿`：只生成策略创建 payload，便于检查参数，不会创建真实策略记录。
- `创建新策略并绑定`：先调用草稿接口，再调用现有策略创建接口，最后把新策略绑定到当前 workflow。
- `绑定所选现有策略`：不创建新策略，直接把下拉框里选中的已有策略绑定到当前 workflow。

当前页面把“创建新策略并绑定”和“绑定所选现有策略”视为互斥的一次性入口；当 workflow 已绑定后，这两个动作会被锁定，避免误以为可以重复绑定。

草稿接口：

- `POST /strategy-studio/strategies/draft`

默认模板：

- `strategy_studio_signal`

### 6.7 发布当前 Workflow Spec 到运行时

绑定策略之后，应该发布当前 workflow 对应的运行时配置。

这一步会调用：

- `POST /strategy-studio/spec/deploy`

作用：

- 把当前 workflow 归一化为 `Strategy Spec`
- 计算并持久化 `specHash`
- 生成新的 `deployVersion`
- 把 spec 发布到 `specDeployTopic`
- 记录到 Deployment History

只要 workflow 节点、订阅、风险配置或 execution wiring 有变化，都应重新执行一次这一步。

`deployVersion` 表示“运行时配置发布版本”，不是绑定版本，也不是 workflow 编辑版本。

- 绑定策略时不会增加 `deployVersion`
- 启动/停止策略时不会增加 `deployVersion`
- 只有发布新的运行时配置时才会增加 `deployVersion`

当前前端会阻止“配置未变化时重复发布”，避免无意义地把版本号不断加 1。

### 6.8 启动或停止已绑定策略

`启动已绑定策略` / `停止已绑定策略` 操作的是 `strategy_service` 中的策略实例，不是 Strategy Studio 自己的 workflow 状态。

对应动作：

- 启动：调用策略服务 `start`
- 停止：调用策略服务 `stop`

页面要求先完成“绑定策略”和“发布 Workflow Spec”，再允许首次启动，目的是避免策略实例启动后仍使用旧配置或没有运行时配置。

### 6.9 查看运行状态与日志

在 `运行状态` 标签页中可以看到：

- 每个节点最近一次运行结果
- 最近一次 `dataContext`
- audit 事件
- audit issues
- llm logs

上线后的每一步都会向 audit 服务提交事件；失败节点会以 `error` 级别写入，便于在 audit 服务里排查。

### 6.10 发布测试信号

填写：

- `symbol`
- `BUY / SELL / CLOSE`
- `quantity`

点击发布后，Strategy Studio 会把消息写入：

- `strategy_studio.trade_signals`

然后由 `strategy_service` 中的 `strategy_studio_signal` 策略消费。

## 7. 关键接口

### 7.1 Strategy Studio Service

- `GET /healthz`
- `GET /strategy-studio/workflow context`
- `PUT /strategy-studio/workflow context`
- `GET /strategy-studio/blueprints/default`
- `GET /strategy-studio/options/capability`
- `POST /strategy-studio/strategies/draft`
- `POST /strategy-studio/signals/publish`
- `POST /strategy-studio/stages/run`

### 7.2 Main API Gateway

- `GET /strategy-studio/*`
- `GET /api/strategy-studio/*`

两套路由都经过主程序鉴权和代理。

### 7.3 Market Data

- `GET /market/options/capabilities`

这是当前阶段最重要的开发门禁接口。

## 8. 日志与审计

当前链路使用统一审计基础设施：

- `AUDIT_COLLECTOR_URL`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit_middleware.py`

建议检查：

- `logs/strategy_studio_service/*`
- `logs/service_watchdog.collector.queue.jsonl`
- Audit 页面中的相关事件

当前会产生的关键事件包括：

- workflow context 保存
- stage 运行
- signal 发布
- binding 更新
- 上线 / 下线后的异常可在 Audit 页面中查看

## 9. 排查建议

### 9.1 页面打不开或接口 503

优先检查：

- `STRATEGY_STUDIO_SERVICE_URL`
- `http://127.0.0.1:8112/healthz`
- 主程序是否已注册 `strategy-studio` 服务

### 9.2 readiness 一直是 blocked

优先检查：

- `http://127.0.0.1:8102/market/options/capabilities`
- market_data 是否已启动并注册到 Redis 服务发现
- `REDIS_URL` 是否指向包含 `market-data` 注册信息的 Redis 实例

### 9.3 发布信号成功，但策略没反应

优先检查：

- 是否已创建 `strategy_studio_signal` 类型策略实例
- `STRATEGY_STRATEGY_STUDIO_SIGNAL_CHANNEL`
- workflow context `workflow_id`
- 策略实例的 `symbol_whitelist`

### 9.4 Docker Compose 启动失败

优先检查：

- `strategy-studio-service` 容器是否成功生成 `cloud/config/strategy_studio_service.env`
- Compose 网络 `stack` 是否存在
- `market-data-service` 和 `strategy-service` 是否已启动

## 10. 当前限制

- 还没有真实的 `GET /market/options/chain`
- 还没有真实的 `GET /market/options/greeks`
- 帖子里的完整 options ranking 还没有进入自动化
- 当前更适合用来验证 pipeline 设计与运行边界，而不是直接上线实盘
