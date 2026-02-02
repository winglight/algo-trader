# 新闻服务模块重设计方案

本文针对 **winglight/algo-trader** 仓库中的新闻服务（News Service）模块，按照用户需求进行详细的功能分解，并给出具体的开发设计方案。方案涵盖数据流、接口规格、数据模型、模块交互、Prompt 模板管理、风控逻辑、可扩展架构、测试部署及安全性能等内容。所有核心设计点均对应代码级实现的改动或新增，力求为后续开发提供可操作的指导。

## 1. 需求拆解与映射

根据用户要求，分解出以下关键功能点，并说明它们对新闻服务模块的具体改动：

- **新闻源接入（News Ingestion）**：原需求要求从 IB 等渠道获取新闻。方案：新增 IB 新闻源适配器，使用 Interactive Brokers API 拉取新闻【81†L139-L148】。在 `IngestionSettings.sources` 中配置 IB 源（如`ib-finance-news`），并实现对应的 `NewsIngestor` 批量拉取。拉取后通过 `NewsIngestor._coerce_record` 标准化并存入数据库或仓库（参见【75†L104-L112】）。【75†L104-L112】【81†L139-L148】

- **行情与账户信息查询**：需求要求提供当前交易符号的最新价格、持仓和账户状态。方案：在新闻服务中调用 IB Async 接口获取行情及账户信息，或调用算法主程序提供的查询 API。这可能在数据处理链的输入部分调用，如在生成Prompt前查询：`price = ib.reqMktData(...)`，【81†L139-L148】表明 IB Async 可获取实时数据。此外，持仓可通过 `ib.accountSummary()` 或主程序数据库获得。

- **LLM 接入与交易指令输出**：核心需求是使用本地 LLM 根据新闻和市况生成交易指令。方案：在新闻服务中新建调用本地 LLM 的逻辑，例如增加 `LlmPredictor`，对接 Streaming Dialogue API。将收集到的新闻内容、价格、持仓等信息按Prompt模板组织后，调用 LLM 接口（可参考内部文档）。得到 LLM 输出后解析为结构化的交易指令（如【25†L201-L206】所示的“买入/卖出/止损/止盈”格式）。这些指令存入数据库并通过发布者（SignalPublisher）发送给交易执行模块。

- **Prompt 模板管理**：需求要求支持可编辑的 Prompt 模板。方案：新增 `PromptTemplate` 实体及相关API，用于存储和编辑 Prompt。前端提供编辑界面（参照现有新闻工作台【3†L8-L17】），后端提供 CRUD 接口。模板内容可包含占位符（如`{{symbol}}、{{news}}`等）并保存多版本。

- **配置管理与插件化**：需求要求可配置新闻源、交易参数等。方案：在 `news_service.yml` 或环境变量中配置可选新闻源列表、采集频率、交易符号清单、风控阈值等【78†L25-L33】【78†L109-L118】。采用插件化设计：通过接口协议（如继承 `NewsIngestor`）增加新数据源，交易符号通过配置表或文件动态管理，易于扩展。  

- **风险管理与交易逻辑**：要求 AI 决策时遵守风险最小化原则（如【25†L201-L206】【25†L183-L189】）。方案：LLM 输出后由系统进行第二步校验，限制仓位和止损范围。可配置最大仓位比例、单笔最大亏损阈值等。对突发重大新闻（可利用 `NewsImpactFlag`【59†L75-L84】【59†L127-L135】监控）触发全局平仓逻辑。任何违反限制的指令将被系统拒绝或自动调整。

- **交易执行集成**：新闻服务需将指令交给主程序下单。方案：利用 Redis 发布/订阅机制（`SignalPublisher`），为交易指令建立专属频道，例如 `news_service.trade_signals`。LLM生成的指令经解析后发布到该频道，主程序订阅后调用 IB Async 下单（示例见【52†L372-L379】）。也可考虑为开发测试提供 RESTful 回调接口。

每个需求对应的技术实现见下表概要映射：

| 功能点             | 改动/新增内容                               | 代码位置/说明                     |
|--------------------|-------------------------------------------|----------------------------|
| 新闻源接入         | 添加 IB Source 设置和 `NewsIngestor` 实现   | `IngestionSettings.sources`【78†L25-L33】；`NewsIngestor.ingest_batch`【75†L37-L45】 |
| 行情账户查询       | 引入 IB Async 接口调用                     | 新增模块调用 `ib.reqMktData`、`ib.accountSummary`【81†L139-L148】 |
| LLM 交易指令生成   | 新建 LLM 调用逻辑，解析指令模型             | 新增 `LlmPredictor` 组件，调用本地 LLM API 文档；**参考**【25†L201-L206】 |
| Prompt 模板管理    | 新增 `PromptTemplate` 数据表与CRUD接口      | 设计 `prompt_templates` 表和 `/prompts` API |
| 风控逻辑           | 指令前后校验（仓位限额、止损范围等）        | 新增风险校验模块；利用 `NewsImpactFlag`【59†L75-L84】 |
| 交易执行           | 发布指令至执行模块                        | 使用 Redis Channel (如`news_service.trade_signals`)，示例【52†L372-L379】 |
| 可配置与插件       | 配置文件定义新闻源、风控阈值、交易标的等     | `news_service.yml` 和 `IngestionSettings`【78†L25-L33】 |
| 前端交互接口       | 新增Prompt编辑界面、监控面板               | 对接现有 UI，或提供 Streamlit 页面等 |  

## 2. 数据处理流程

新闻服务的数据处理流程如下：  

1. **新闻采集**：后台周期性或按需通过不同源拉取新闻数据。以 IB 为例，使用 `ib_async` 客户端连接 TWS/Gateway，调用 `reqNewsProviders()` 获取可用源，然后针对感兴趣合约调用 `reqHistoricalNews(conId, providerCodes, ...)` 获得新闻摘要，再调用 `reqNewsArticle(providerCode, articleId)` 获取正文【81†L139-L148】。其他源可通过 RSS、网页抓取或API接口获取新闻JSON。

2. **数据标准化**：将不同来源的新闻归一化为统一格式。例如`NewsIngestor.ingest_batch` 接受 `RawNewsRecord` 或字典，调用 `_coerce_record` 方法转成数据库字段（`id、source、title、summary、symbols、sentiment、published_at`）【75†L104-L112】。符号（symbols）转换为大写列表；时间字段统一为 UTC。

3. **存储入库**：归一化后的新闻条目存入数据库`news_article`表（或持久化存储），字段与`NewsItem` Pydantic模式一致【65†L17-L26】【75†L104-L112】。可考虑为新闻正文和分析结果新增字段（如`content_full`存储全文）。设置索引：`published_at`、`symbol`等，用于后续查询和统计。

4. **Prompt 生成**：当触发策略执行时，新闻服务收集最新数据：调用行情/账户接口获取每个目标交易符号的当前价格和持仓；查询新闻数据库中最近时段相关新闻（按符号、时间过滤）。然后依据Prompt模板将这些信息拼接成完整Prompt（“系统提示+用户输入”），如：“当前AAPL价格x，持仓y；最新消息：……请给出交易建议。”【30†L62-L65】。

5. **LLM 推理**：将Prompt通过 HTTP 或流式接口发送给本地 LLM 服务（参考内部文档）。LLM 接收到包含多只股票新闻和市场信息的输入后，生成交易决策指令。输出应包含目标股票、操作类型（做多/做空/平仓等）、头寸数量、止损价、止盈价、逻辑说明等字段。

6. **指令解析与校验**：将 LLM 返回的指令解析成结构化数据模型（如列表字典）。系统执行逻辑校验：检查仓位限额和止损止盈合理性（例如，止损不得低于当前市价以下10%，头寸不得超过最大仓位等）。若不符合配置条件，可拒绝或修改指令。

7. **发布执行**：合规的指令作为事件通过 Redis 发布（如使用`news_service.trade_signals`频道）。具体实现可通过现有 `SignalPublisher` 模块扩展，或编写新发布者类。交易主程序订阅此频道后接收指令并调用 IB 接口下单【52†L372-L379】。此外，可记录指令日志供审计。

下图为简化的数据处理流程示意（文字描述）：  

```
[IB API] --新闻数据--> [NewsIngestor] --标准化--> [news_article表] --查询--> [PromptBuilder] --拼接--> [LLM API] --指令--> [InstructionParser] --校验--> [Redis发布] --> [交易执行模块]
```

## 3. API 规格设计

在现有新闻服务 REST API 基础上，新增和修改如下接口：

- **获取新闻列表**  
  - **GET** `/news-service/news`  
  - **参数**：`symbol`（可选，按股票代码筛选），`limit`（返回条数）【57†L48-L57】。  
  - **响应**：`NewsQueryResponse`，包含新闻列表（每项`NewsItem`）和总数【65†L17-L26】【65†L29-L34】。  
  - **改动**：支持新的查询过滤（如时间范围、来源筛选）；返回可能新增`content_full`字段。

- **触发新闻采集**  
  - **POST** `/news-service/news/ingest`  
  - **请求**：可指定`source`（如`ib-reuters`）和可选`symbol`列表，或为空表示采集所有配置源。  
  - **响应**：采集结果摘要，如新入库文章ID列表。  
  - **说明**：此接口用于手动或定时任务触发新闻拉取。后台调用`NewsIngestor.ingest_batch`完成数据抓取并入库。

- **Prompt 模板管理**  
  - **GET** `/news-service/prompts`：列出所有模板（包括ID、名称、内容、变量说明）。  
  - **GET** `/news-service/prompts/{id}`：获取指定模板详情。  
  - **POST** `/news-service/prompts`：创建新模板（请求体含`name`、`content`、`variables`）。  
  - **PUT** `/news-service/prompts/{id}`：更新模板内容或变量。  
  - **DELETE** `/news-service/prompts/{id}`：删除模板。  
  - **数据模型**：`PromptTemplate(id, name, content, variables, version, updated_at)`。

- **生成交易指令（LLM 推理）**  
  - **POST** `/news-service/llm/generate`  
  - **请求**：JSON 格式，包含目标股票列表、时间戳（默认为“当前”）、选择的 Prompt 模板ID，以及是否发布操作（`publish`: true/false）。如：  
    ```json
    {
      "symbols": ["AAPL","TSLA"],
      "template_id": "news_trading_v1",
      "publish": true
    }
    ```  
  - **响应**：`TradeInstructionResponse`，含模型ID、生成的指令列表（每条包括`symbol`、`action`、`quantity`、`SL`、`TP`、`note`等）。如：  
    ```json
    {
      "model_id": "gpt5-chat-2026",
      "instructions": [
        {"symbol":"AAPL","action":"BUY","quantity":10,"SL":145.0,"TP":160.0,"note":"..."},
        {"symbol":"TSLA","action":"SELL","quantity":5,"SL":620.0,"TP":580.0,"note":"..."}
      ]
    }
    ```  
  - **说明**：该接口将内部调用 LLM 服务生成指令，并根据`publish`决定是否将指令通过 Redis 发布给交易模块。

- **发布历史指令查询**  
  - **GET** `/news-service/trades/recent`  
  - **参数**：`limit`（可选，返回最新多少条指令）。  
  - **响应**：`RecentTradesResponse`，包含已发布指令摘要列表（含ID、symbol、action、quantity、SL、TP、timestamp等）。  
  - **用途**：前端或运维查看最近AI交易指令执行情况。

- **用户身份与权限**  
  - 所有接口需经过鉴权（如Bearer Token），并检查权限。现有代码使用`get_current_user`【57†L48-L57】实现用户验证，同理对以上新接口也应加入依赖认证机制。

下面对关键信息接口做比较总结：

| 接口              | 方法  | 请求示例                              | 返回示例                            | 说明                           |
|-------------------|-----|-------------------------------------|-----------------------------------|------------------------------|
| `/news-service/news`   | GET | `?symbol=AAPL&limit=50`            | `{"items":[{NewsItem},...],"total":100}`【57†L48-L57】【65†L29-L34】 | 获取存储新闻列表，可按符号过滤 |
| `/news-service/news/ingest` | POST| `{"source":"ib-reuters","symbols":["AAPL"]}` | `{"ingested_ids":["ib-reuters:123","..."]}` | 触发指定源新闻拉取并入库 |
| `/news-service/prompts`   | POST| `{"name":"Prompt1","content":"...","variables":["symbol","news"]}` | `{"id":"uuid-1","version":1}` | 创建新的Prompt模板 |
| `/news-service/prompts/{id}`| PUT | `{"content":"新的Prompt内容..."}` | `{"id":"uuid-1","version":2}` | 更新模板内容，增加版本 |
| `/news-service/llm/generate`| POST| `{"symbols":["TSLA"],"template_id":"tmp123","publish":true}` | `{"model_id":"gpt5","instructions":[{"symbol":"TSLA","action":"BUY",...}]}` | 基于新闻和行情生成交易指令 |
| `/news-service/trades/recent`| GET| `?limit=10`                      | `{"trades":[{"symbol":"TSLA","action":"BUY",...}]}` | 查询最近已生成的交易指令 |

## 4. 数据模型与数据库设计

对原有数据模型进行扩展，并新增以下实体以支持新功能：

- **新闻文章（news_article）**：对应当前的`NewsItem`。字段包括：
  - `id` (PK)：主键，如“source:UUID”【75†L104-L112】。
  - `source` (varchar)：新闻来源名称。
  - `title` (text)：标题。
  - `summary` (text)：摘要。
  - `content_full` (text, 新增)：新闻全文（用于LLM分析时提供完整上下文）。
  - `symbols` (varchar[], 可JSON)：关联股票符号列表【75†L106-L112】。
  - `sentiment` (float)：情感分数（可选，用于辅助筛选）。
  - `published_at` (datetime)：发布时间【75†L104-L112】。
  - `created_at` (datetime)：入库时间。

- **交易指令（trade_instruction）**：存储由 LLM 生成并发布的指令。
  - `id` (PK, serial)：指令ID。
  - `symbol` (varchar)：股票代码。
  - `action` (enum：`BUY`,`SELL`,`HOLD`等)：操作类型。
  - `quantity` (float)：操作数量（可为股份数或金额）。
  - `sl_price` (float)：止损价，`tp_price` (float)：止盈价。
  - `confidence` (float, 可选)：LLM输出自信度。
  - `reason` (text, 可选)：LLM生成理由或备注。
  - `news_ref` (FK news_article.id, 可选)：相关新闻ID（若指令基于特定新闻触发）。
  - `created_at` (datetime)：生成时间。

- **Prompt 模板（prompt_template）**：
  - `id` (PK, serial) 或 UUID。
  - `name` (varchar)：模板名称。
  - `content` (text)：模板内容（可含占位符）。
  - `variables` (varchar[], 可JSON)：模板变量列表。
  - `version` (int)：版本号，每次编辑加1。
  - `updated_at` (datetime)：最后更新时间。

- **配置表**：如有需要，可新增 `news_config` 存储全局参数（如默认交易符号列表、风控阈值、LLM模型标识等）。

实体关系说明：
- 一个 `news_article` 对应零或多条 `trade_instruction`（1 对 N），用于记录哪个新闻触发的哪些指令。
- 其他实体如用户可选，与当前用户认证体系集成。

**字段比较示例：**

| 字段/表         | 原有（NewsItem）          | 扩展/新增                         |
| ------------- | ------------------------- | ------------------------------ |
| `news_article`表  | `id, source, title, summary, symbols, sentiment, published_at`【75†L104-L112】【65†L17-L26】 | + `content_full, created_at` |
| `trade_instruction`表 | 无                        | `symbol, action, quantity, sl_price, tp_price, confidence, reason, news_ref, created_at` |
| `prompt_template`表  | 无                        | `id, name, content, variables, version, updated_at` |

## 5. 模块间交互设计

新闻服务与算法主程序的交互主要通过以下方式实现：  

- **Redis 发布/订阅**：使用 `SignalPublisher` 发布交易指令事件。建议新增 Redis 频道（如 `news_service.trade_signals`），让交易执行模块订阅。指令事件载荷即为 `trade_instruction` 的 JSON 表示。现有的情感信号发布机制【73†L22-L31】可扩展用于发布交易信号。

- **REST API 调用**：主程序可通过 HTTP 调用新闻服务的新接口（如 `/llm/generate`）主动获取交易指令，或触发新闻采集。NewsServiceClient（见服务端路由 [57]）需要对应添加新方法。例如，`NewsServiceClient.generate_instructions()` 调用上文定义的 `/llm/generate` 接口返回结果。

- **数据同步**：当需要市场数据或账户信息时，新闻服务可以：1) 通过 Redis 订阅由主程序发布的行情和持仓更新事件；2) 直接调用主程序提供的行情/账户查询接口；3) 自建 IB Async 连接实时获取（示例见【52†L372-L379】）。具体实现可选一种或组合。关键是保证 Prompt 中数据及时准确。

- **下单反馈**：交易指令执行后，主程序应向新闻服务反馈结果（例如通过事件或 API），用于更新指令状态（执行成功/失败、成交价格等）和日志审计。可设计 `/news-service/trades/{id}/result` POST 接口，由主程序调用提交执行结果。

**示例交互序列（文字描述）**：  
1. 用户/定时任务触发 `POST /news-service/news/ingest` 或后台自动采集新闻。  
2. 新闻服务调用 IB API，拉取新新闻，存库。  
3. 在满足触发条件（如新新闻、特定时间点）时，新闻服务调用 `/llm/generate`（内部调用，不一定经HTTP）以LLM生成指令。  
4. 新闻服务解析指令，发布到 Redis。  
5. 算法主程序接收到指令事件后，通过 IB Async 下单，并将结果反馈新闻服务。  

## 6. Prompt 模板设计与管理

Prompt 模板用于指导 LLM 生成交易决策。设计要点：  

- **模板格式**：每个模板包含固定的系统提示（如“你是专业交易分析师”）和用户提示（包含变量）。例如：  
  ```
  System: 你是金融市场专家，精通股票交易分析。
  User: 当前时刻市场信息：符号{{symbol}}现价{{price}}，持仓{{position}}。相关新闻摘要：{{news}}。请根据这些信息，给出建议的交易操作（买入/卖出/持有），并指定仓位、止损止盈价格。
  ```  

- **存储与版本**：模板存数据库`prompt_template`表，保存内容和可用变量列表。每次修改都增加版本号。前端界面可显示历史版本供回滚。

- **占位符机制**：在接口生成Prompt时，由代码将真实数据填入变量位置（如表所示模板）。占位符采用`{{var}}`格式，与`news_service.yml`或运行时数据绑定。

- **管理接口**：通过前述API管理模板。前端可提供富文本编辑器和预览功能，帮助用户确认Prompt格式。每个模板附带说明文档，指导哪些变量必填、格式要求。

- **示例模板**：可提供示例供参考，例如Velu Sankaran的设计【30†L163-L170】，其中明示让GPT-4返回“清晰、可执行的分析结果”。

## 7. 风险管理与交易逻辑

- **风险目标**：遵循“在可控风险下最大化收益”原则【25†L183-L189】。交易指令生成前后均做风控检查。
  
- **硬性限额**：系统配置最大仓位比例、单次交易最大资金占比等。例如可在配置中设定`max_position_percent=0.1`。当LLM建议头寸超限时，拒绝并报警。

- **止损止盈范围**：LLM输出的止损/止盈价位需在合理区间。实现时可检查，如止损须低于当前价一定比例内，否则自动调整到最大允许值。

- **高影响新闻**：利用 `NewsImpactFlag` 检测重大新闻（关键事件、极端情绪等）【59†L75-L84】。若发生全局性负面新闻且持有相关头寸，可强制提前平仓。

- **决策稳定性**：可采用策略要求LLM给出操作理由，方便人工验证。必要时可限制LLM的决策频率，避免过度交易（例如“至少持仓一分钟后才能再次交易”）。

- **合规审计**：所有LLM指令均记录 `trade_instruction` 表，带有`reason`和`confidence`字段，供事后风控团队回顾。

## 8. 可扩展性与插件架构

- **新闻源插件**：通过`SourceSettings`配置和接口设计，实现插件模式。新增新闻源时，只需在 `IngestionSettings.sources` 增加配置项，并编写对应适配器（可继承 `NewsIngestor` 或独立脚本）来抓取并填充 `RawNewsRecord`。例如，添加 `sources: - name: ib-news - name: rss-feed`。

- **策略插件**：除了 LLM，还可插入其他分析策略（如机器学习模型、技术指标）。设计时确保策略组件解耦，可通过策略工厂加载不同预测器。例如增加接口 `PredictorDependency`，既可以是 LLM 也可替换为传统模型。

- **符号及参数扩展**：交易标的列表、交易参数（止损比例、频率）等通过配置或数据库管理。新标的只需在配置里添加即可自动纳入数据流程。

- **容器化与微服务**：新闻服务本身已采用 FastAPI+Docker 结构（参见 `Dockerfile.news-service`【69†L1-L3】）。后续功能可分拆为子服务（如单独的 Prompt 管理服务）。

- **接口契约**：为插件定义清晰接口协议，例如：  
  - 新闻源插件接口：`fetch_news(conId: int, since: datetime) -> list[RawNewsRecord]`。  
  - 策略插件接口：`generate_instructions(news_items, market_data) -> list[TradeInstruction]`。  
  - 发布模块接口：`publish_instructions(signals: list) -> None`。  

这样后续增加新功能（如社交媒体数据）只需实现相应接口。

## 9. 测试与部署

- **单元测试**：为新增功能编写单元测试。例如：  
  - 测试 `NewsIngestor._coerce_record` 对各种输入的转换正确性【75†L104-L112】。  
  - 模拟新闻数据、调用 `/llm/generate` 接口（可使用假LLM返回），验证解析后的指令结构和风控逻辑。  
  - 测试 Prompt 模板接口的 CRUD 操作及变量替换正确性。

- **集成测试**：搭建完整环境模拟消息流：  
  1. 插入测试新闻，触发 `/llm/generate`。  
  2. 伪造 LLM 输出JSON，经系统解析并发布到 Redis。  
  3. 交易执行模块收到消息后，下单并回传结果，系统记录更新。  
  验证从新闻到下单闭环逻辑正确。

- **示例测试用例**：  
  - **新闻触发测试**：输入最新新闻包含正面消息，执行 `/llm/generate`，预期返回买入信号。  
  - **风控限额测试**：模拟 LLM 返回超大订单量，系统应拒绝并返回错误信息。  
  - **模板管理测试**：创建一个模板、编辑、再生成Prompt，确认变量生效。

- **回归测试**：确保新增接口未破坏原有功能，比如传统情感预测接口仍工作正常。

- **迁移与部署**：  
  - 如果使用关系型数据库，需要设计迁移脚本创建新增表及字段（例如使用 Alembic）。  
  - 更新 `docker/Dockerfile.news-service`，安装 IB Async 和 LLM 客户端依赖。  
  - 配置说明文档更新：增加 `IB_HOST/PORT`、`LLM_API_URL` 等环境变量和示例配置。  
  - 部署时可先采用影子部署并逐步切换到新版服务，避免一次性风险。

## 10. 安全性与性能优化

- **认证与权限**：所有新加接口均应继承现有的 `get_current_user` 依赖【57†L48-L57】进行身份验证。敏感操作（如下单）需要管理员或交易策略角色权限控制。

- **输入验证**：通过 Pydantic Schemas 对请求数据严格校验（如合法股票代码、价格范围等）。防止注入攻击或格式错误。Prompt 模板内容也要检测非法内容或长度限制。

- **速率限制**：对 `/llm/generate` 接口实施限流，防止短时间过多请求导致 LLM 过载。使用缓存（如 `PredictionCache`【73†L147-L155】）缓存相似Prompt的结果，可减少重复调用。

- **数据加密**：确保数据库中存储的任何敏感信息（如 API 密钥、用户令牌）经过加密。通信使用 HTTPS/TLS 加密。Redis 连接使用 ACL 机制。

- **审计日志**：记录所有生成的交易指令和系统决策过程，便于事后审计与回溯。可以引入 ELK 或 Grafana 等工具对日志进行集中监控。

- **性能调优**：  
  - 新闻采集、LLM 调用等为耗时操作，应设计为异步任务或分布式执行。  
  - 利用 Redis 发布订阅可解耦组件，提高并发吞吐。  
  - 对热点查询（如最近新闻、常用Prompt）进行缓存。  
  - 确保数据库对高频查询的字段（符号、时间）建立索引。

---

**参考资料：**  
- Winglight News Service 代码与文档【75†L104-L112】【65†L17-L26】【57†L42-L50】；  
- IB Async 新闻接口示例【81†L139-L148】；  
- ObsideAI 新闻驱动交易实验【25†L183-L189】【25†L201-L206】；  
- Velu Sankaran LLM 交易案例【30†L62-L65】【30†L163-L170】；  
- TradingAgents 多智能体框架【49†L84-L90】【49†L102-L104】；  
- StockBench 智能交易基准【29†L23-L32】。  

以上设计方案详尽覆盖所有用户需求点，为开发者提供了明确的模块更改、数据模型和接口规范指导。各部分引用相关源码以确保方案与现有实现兼容，并借鉴前沿研究成果确保设计的完备性和可行性。