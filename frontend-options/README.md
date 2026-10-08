# Local 期权工作台

独立 TypeScript/Vite 前端，通过同源 `/options-api/v1` 调用现有 Local Gateway，使用主界面的 `algoTrader.accessToken`。页面不直连交易服务。

本阶段提供接收箱签名文件导入、来源/腿详情、组合与轮次摘要查询、账户/标的/状态筛选、分页及详情、状态事件提示。详情仅点击后读取，切换页面或后台隐藏时结束原事件连接。接收箱可读取现有已连接账户，提交只读复核、选择通过复核的方案并接受为本地草案。账户切换仍使用主界面既有流程；此处不激活账户。交易组合提供下一版参数编辑、逐腿 A/手填来源、报价方案生成/采用、服务端预检和人工确认，以及单轮启动、每日首轮许可和停止计划交易日新开仓。未确认修订不显示启动按钮。运行轮次提供取消剩余入场、平仓、收紧止损、OPEN/CLOSE 改价和显式确认的紧急接管，以及持久控制回执查询；订单与对账页面提供按轮次摘要、账户/标的/状态/交易日/计划版本筛选和按需委托、成交/费用、实际归属持仓标签，以及选定真实成交后的账户费用人工归属；到期与动作日历提供计划时刻/合约日期筛选与券商边界详情；运行健康与操作审计提供只读进程、队列和持久事件查询。绩效、设置等其余页面仍待后续 F02 阶段接入。

## 本地运行

在此目录执行 `npm ci --ignore-scripts`、`npm run dev`。默认地址为 `http://localhost:5175/options/inbox`，API 代理到 `http://127.0.0.1:8000`；可用 `VITE_DEV_PROXY_TARGET` 指定现有 Gateway。

集成主前端时，在 Local 根目录的前端环境设置 `VITE_OPTIONS_UI_ENABLED=true`，同时运行两个前端。主前端 dev/preview 将 `/options/` 转到本工作台；默认目标 `http://localhost:5175`，容器内由 Compose 的 `OPTIONS_FRONTEND_DEV_URL` 指向独立前端容器。应从主前端同一地址登录并点击 Options，确保使用同源登录存储。

## 服务与容器

按 `config/options_service.env.example` 准备未跟踪的 `config/options_service.env`，使用既有 Local 数据库、Redis、JWT_SECRET 和 options 服务令牌。启用导入还须配置已有签名信任、租户/实例/受众；不设置演示密钥或自行开启账户。Options 启动后向既有 Redis 注册 `options`，Gateway 按服务发现转发。

`docker/docker-compose.yml` 的可选 `options` profile 包含独立 options-service 和 frontend-options；默认流程不启动它们。构建使用各自 Dockerfile，期权前端有独立 package-lock。生产主 Nginx 的 `/options/` 和 `/options-api/` 分别转发静态前端与 Gateway，API 事件流关闭缓冲。主前端镜像入口开关是构建参数 `VITE_OPTIONS_UI_ENABLED`，默认 false。

本次只验证源码构建与隔离调试，没有构建/部署容器，也没有连接真实券商。

## 验证

`npm run build` 检查类型并生成独立 dist。浏览器主流程位于 `tests/test_workbench.py`，使用隔离 API 输入验证可见页面请求、按需详情、导入、页面错误和移动端宽度；运行前启动 dev server，默认测试地址 `http://127.0.0.1:24175`，可用 `ATI_OPTIONS_UI_TEST_URL` 修改。Playwright 使用系统 Chrome，可用 `CHROMIUM_EXECUTABLE` 修改。截图输出到忽略的 `test-results/`，不能作为真实账户交易证据。

交易参数通过 POST `/baskets/{id}/preferences` 提交；服务端从已接受来源固定腿、账户与映射，初始单腿 tick 必须有明确账户能力证据。该接口与原 draft/proposal/review/confirm/start 共用持久幂等和 CAS，不接受浏览器修改合约、伪造认证或金额权威。签名净价、限额与止盈止损均保留 Decimal 字符串，原 Risk 仍独立核对。

运行操作通过显式读取 `/rounds/{id}/control-context` 获取轮次、保护和委托版本。紧急面板展开后才读取 Orders writer；普通保护读取不改变持久计划。请求受理与控制指令处理成功均不代表实际平仓，持仓终态仍以既有保护和对账结果为准。

界面依据 `cloud/docs/ati_options_v9/ATI_Local_Options_V9.html` 的 Local 浅色视觉与 V9.2 双栏确认页：190px 白色侧栏、65px 顶栏、状态摘要、左侧固定腿 A/B/手填价格区与确认/开始操作、右侧冻结计划与阶段条。A 价与采用价读取已保存的 draft.price_layers；缺失报价显示未知，未认证 B 价不提供假数值。打开详情后隐藏列表，可返回列表；hash/合约身份默认折叠。使用真实接口与现有门控，不复制原型的播放行情或演示认证控件。

GET `/rounds/{id}/execution?kind=groups|fills|lots&limit=50` 从已保留的准备回执确定 Orders 查询范围，仅返回本轮可见视图的有界分页；不透传全账户 ownership 或其他组合。游标绑定用户、轮次、视图及金融事实版本，事实更新后返回 409，刷新首页继续。Orders 观察时间变化本身不会令分页失效。读取不依赖研究上传同意，不生成交易或上传数据。未准备、缺费用和未知提交均保留明确状态，未显示标签不请求，收起/返回/隐藏页面取消原查询。

日历列表 GET `/calendar` 只返回当前用户组合的有界事项摘要：允许入场、入场截止、必须退出和合约到期日期；当前活动轮次的冻结 spec 优先，其次确认计划和草案。到期日期没有确切时刻，不用午夜或收盘时间填充。支持账户/环境/标的/组合/状态/事件类型/计划版本过滤及绑定查询范围的游标；API 的 from_date/to_date 按计划交易日（无计划时按合约日期）过滤。只有点击“查看券商边界”才读取 GET `/baskets/{id}/calendar?trade_date=YYYY-MM-DD`，由已有 Market 客户端获取当前账户逐腿会话、券商入场/平仓及行权截止、认证状态和来源有效期；缺失边界保持未知。该读取不会确认计划、生成许可、改变保护或发送订单，关闭/切换/隐藏页面取消原详情请求。

在“成交与费用”中点击某笔未撤销成交的“归属账户费用”后，才请求该组合账户的 `/fees/pending` 分页；界面显示原生金额/退款、来源、类型和日期，不允许输入金额。选定费用并填写依据后，通过已有 `/fees/allocate` 提交 fee_key/hash、fill_id、当前费用修订及原因，身份/账户仍由服务端取得。成功保留暂计回执，禁止重复提交，关闭面板并刷新成交视图可继续处理其他费用；冲突或未知结果须先核对当前事实。切换标签、轮次、刷新成交或关闭页面取消原面板请求，不自动关联费用，不改变持仓张数。

运行健康 GET `/operations/health` 展示当前进程交易/交换循环的实际观察、数据库读取、当前用户的持久控制/研究 outbox 数量和分页轮次；依赖仅显示是否配置，连接可用性明确为未探测，不能据此推断账户认证或持仓保护。审计 GET `/audit` 按用户隔离并按事件类型/对象 ID 筛选、倒序分页，仅返回摘要；点击后才 GET `/audit/{sequence}` 核对持久事件内容并跳转对应对象。技术追踪默认折叠，查看和刷新不触发交易、自动上传、重试或重启。
