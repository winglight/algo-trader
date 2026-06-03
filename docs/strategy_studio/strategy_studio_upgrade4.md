# Algo Trader 云端 Studio 自动化策略研究与本地 Paper 绩效评估系统设计方案

## 1. 文档目的

本文档设计一个基于 Algo Trader 现有流程的策略研究自动化系统。

系统分为两个相互独立但可衔接的环境：

1. 云端 Studio 环境
2. 本地 SPEC 策略服务环境

云端 Studio 的重点是：

* 自动发现 Strategy Ideas
* 自动总结策略来源
* 调用 LLM 给出 AI 初步评估
* 在 Research Inbox 中辅助用户筛选策略
* 在现有 Preset、Workflow、Backtest 流程完成后，对回测结果进行 LLM 评估

本地 SPEC 策略服务的重点是：

* 对用户已经人工导入的 Paper 策略进行绩效采集
* 定时生成绩效评估
* 输出日报、周报、月报
* 给出保留、暂停、优化、淘汰建议

本文档不重新设计系统已有功能，例如：

* Preset 生成
* Workflow 生成
* 回测执行
* 本地策略导入
* 本地策略运行
* 本地风控执行

这些能力视为系统现有流程，本文档只设计其前后的新增自动化能力与评估能力。

---

## 2. 设计原则

### 2.1 不打破现有流程

本系统不是重建 Algo Trader，而是在现有流程上增加自动化辅助能力。

现有核心流程保持不变：

```text
用户选择策略 idea
    ↓
生成 Preset
    ↓
生成 Workflow
    ↓
执行回测
    ↓
用户判断是否导入本地 SPEC 策略服务
    ↓
本地 Paper 策略运行
```

新增能力只围绕以下部分展开：

```text
回测前：
- 自动收集策略 idea
- 自动总结策略内容
- 自动 AI 初步评估
- 辅助用户筛选

回测后：
- LLM 自动评估回测结果
- 辅助用户判断是否值得进入 Paper 测试

本地运行后：
- 自动采集 Paper 绩效
- 自动生成绩效报告
- 自动给出策略处理建议
```

---

### 2.2 云端 Studio 与本地 SPEC 策略服务分开设计

云端 Studio 和本地 SPEC 策略服务是两个独立环境。

```text
云端 Studio
- 负责策略研究阶段
- 负责 Strategy Ideas 管理
- 负责 AI 初步评估
- 负责回测结果 AI 评估
- 到回测阶段结束

本地 SPEC 策略服务
- 负责 Paper 策略运行后的绩效评估
- 负责运行数据采集
- 负责日报、周报、月报
- 不负责自动研究新策略
```

云端 Studio 不直接控制本地策略生命周期。

本地 SPEC 策略服务不自动从云端 Studio 拉取策略，也不自动创建、修改或淘汰策略。

---

### 2.3 每一步内部自动化，步骤之间人工触发

本系统虽然是自动化系统，但不是端到端无人值守系统。

真正自动化的是每一步内部操作，而不是步骤之间自动跳转。

```text
自动：
- Strategy Ideas 自动抓取
- Strategy Ideas 自动总结
- Strategy Ideas 自动评分
- 回测结果自动分析
- Paper 绩效定时评估
- 日报、周报、月报自动生成

人工：
- 是否生成 Preset
- 是否生成 Workflow
- 是否执行回测
- 是否导入本地 SPEC 策略服务
- 是否启用 Paper 策略
- 是否保留、暂停、优化、淘汰策略
```

这样可以避免系统过度自动化导致策略质量失控，同时保留 AI 辅助带来的效率提升。

---

## 3. 系统总体流程

完整流程如下：

```text
Strategy Ideas 自动采集
    ↓
LLM 自动总结与初步评估
    ↓
Research Inbox 展示候选策略
    ↓
用户人工选择是否继续
    ↓
用户按现有流程生成 Preset
    ↓
用户按现有流程生成 Workflow
    ↓
用户按现有流程执行回测
    ↓
LLM 自动评估回测结果
    ↓
用户人工决定是否导入本地 SPEC 策略服务
    ↓
本地 Paper 策略按现有流程运行
    ↓
系统定时采集绩效并生成报告
    ↓
系统给出策略处理建议
    ↓
用户人工决定保留 / 暂停 / 优化 / 淘汰
```

---

## 4. 功能范围

### 4.1 本方案包含的新增功能

本方案设计以下新增或强化能力：

```text
1. Strategy Ideas 自动采集
2. Strategy Ideas 自动去重
3. Strategy Ideas 自动总结
4. Strategy Ideas AI 初步评估
5. Research Inbox 策略候选池
6. 回测结果 LLM 评估
7. 本地 Paper 策略绩效采集模型
8. 本地 Paper 策略定时评估
9. Backtest vs Paper 偏差分析
10. Paper 日报、周报、月报
11. 策略处理建议系统
```

---

### 4.2 本方案不包含的既有功能

以下功能属于系统现有能力，本文档不重新设计：

```text
1. Preset 生成流程
2. Workflow 生成流程
3. Workflow 校验流程
4. Backtest 执行流程
5. 本地策略包导入流程
6. 本地 Paper 策略运行流程
7. 本地风控执行流程
8. Broker / Paper Account 连接流程
9. 订单执行流程
```

本文档只在必要处引用这些流程，作为上下游边界，不对其内部实现做重新设计。

---

## 5. 云端 Studio 设计

## 5.1 云端 Studio 目标

云端 Studio 是策略研究环境。

它的新增目标是提高策略发现和筛选效率。

云端 Studio 主要解决以下问题：

```text
1. 外部策略 idea 太多，用户无法逐个查看。
2. YouTube、Reddit、TradingView、GitHub 中的策略质量参差不齐。
3. 很多策略描述不完整，需要先判断是否值得继续处理。
4. 用户需要在生成 Preset 前获得 AI 参考意见。
5. 回测完成后，用户需要快速理解回测结果是否值得进入 Paper 测试。
```

因此，云端 Studio 新增能力集中在两个阶段：

```text
回测前：
- Strategy Ideas 自动采集
- AI 总结与初步评估
- Research Inbox 筛选辅助

回测后：
- LLM 回测结果评估
- Paper 测试建议
```

---

## 5.2 Strategy Ideas 自动采集

### 5.2.1 支持来源

云端 Studio 支持从以下来源采集 Strategy Ideas：

```text
1. Reddit 策略帖子
2. YouTube 策略视频
3. TradingView 公开策略或公开指标
4. GitHub 策略仓库
5. 用户手工粘贴的策略描述
6. 用户上传的策略笔记
7. 用户自己的交易复盘
```

---

### 5.2.2 自动采集内容

系统定时抓取并保存以下信息：

```text
1. 来源平台
2. 标题
3. 链接
4. 作者
5. 发布时间
6. 抓取时间
7. 原始文本或转录文本引用
8. 提到的交易品种
9. 提到的时间周期
10. 是否包含代码
11. 是否为公开代码
12. 来源权限状态
```

示例数据结构：

```json
{
  "sourceId": "src_001",
  "sourceType": "youtube",
  "title": "MNQ VWAP Pullback Strategy",
  "url": "https://example.com/video",
  "author": "example_author",
  "publishedAt": "2026-06-03T00:00:00Z",
  "collectedAt": "2026-06-03T08:00:00Z",
  "symbolsMentioned": ["MNQ", "NQ"],
  "timeframesMentioned": ["5m", "15m"],
  "hasCode": false,
  "rightsStatus": "public_description",
  "processingStatus": "collected"
}
```

---

### 5.2.3 采集边界

系统只处理用户有权限访问和使用的内容。

允许自动处理：

```text
1. 公开网页内容
2. 公开 YouTube 视频说明和转录内容
3. Reddit 公开帖子摘要
4. TradingView 开源 Pine Script
5. GitHub 开源策略仓库
6. 用户自己上传或粘贴的内容
```

不应尝试：

```text
1. 获取 TradingView Protected Script 源码
2. 获取 TradingView Invite-only Script 源码
3. 绕过平台权限限制
4. 大规模镜像外部平台内容
5. 将外部平台内容作为模型训练数据
```

对于受保护脚本，系统只能保存：

```text
1. 来源链接
2. 作者公开说明
3. 用户可见的策略描述
4. AI 摘要
5. 是否值得进一步人工研究的建议
```

---

## 5.3 LLM 自动总结与初步评估

Strategy Ideas 被采集后，系统自动调用 LLM 进行总结和初步评估。

这一环节发生在用户查看 Research Inbox 之前。

### 5.3.1 LLM 总结内容

LLM 需要自动提取：

```text
1. 策略一句话摘要
2. 策略核心逻辑
3. 适用品种
4. 适用周期
5. 入场条件
6. 出场条件
7. 风控逻辑
8. 是否需要特殊指标
9. 是否依赖外部数据
10. 是否适合当前 Strategy Studio 能力
```

---

### 5.3.2 LLM 初步评分

LLM 对每个 Strategy Idea 给出多维评分：

```text
1. Research Value Score
   策略是否值得进一步研究。

2. Clarity Score
   策略描述是否清楚。

3. Implementability Score
   是否容易转成现有 Preset / Workflow 流程。

4. Risk Score
   策略潜在风险是否较高。

5. Overfitting Risk Score
   策略是否疑似过拟合。

6. Source Reliability Score
   来源是否可信，是否偏营销。

7. Studio Compatibility Score
   是否适配当前云端 Studio 的节点和能力。
```

示例：

```json
{
  "evaluationId": "eval_001",
  "sourceId": "src_001",
  "overallScore": 74,
  "researchValueScore": 78,
  "clarityScore": 70,
  "implementabilityScore": 82,
  "riskScore": 55,
  "overfittingRiskScore": 62,
  "sourceReliabilityScore": 60,
  "studioCompatibilityScore": 85,
  "recommendedAction": "review",
  "strategySummary": "一个基于 VWAP 回调的 MNQ 日内趋势延续策略。",
  "keyLogic": [
    "价格位于 VWAP 上方",
    "EMA20 高于 EMA50",
    "价格回调到 VWAP 或 EMA20 附近",
    "出现看涨反转信号后入场"
  ],
  "missingInformation": [
    "没有明确止损距离",
    "没有明确止盈规则",
    "没有说明是否只交易 RTH 时段"
  ],
  "riskWarnings": [
    "震荡行情中可能频繁假突破",
    "策略可能对滑点敏感"
  ],
  "reasoningSummary": "策略逻辑相对清晰，适合进入现有 Preset 生成流程，但出场和风控规则需要补充。"
}
```

---

### 5.3.3 推荐动作

LLM 可以给出以下推荐动作：

```text
reject
- 明显低质量、规则不清、不可实现或营销味过重。

watch
- 有一定启发，但暂时不适合继续处理。

review
- 值得用户人工查看。

high_priority_review
- 结构清晰、可实现性高，建议优先处理。
```

注意：

```text
LLM 推荐动作只作为参考。
系统不自动进入 Preset 生成。
是否继续处理由用户人工决定。
```

---

## 5.4 Research Inbox

Research Inbox 是云端 Studio 的策略候选池页面。

它展示的是已经经过 LLM 总结和初步评估的 Strategy Ideas，而不是原始内容列表。

---

### 5.4.1 页面目标

Research Inbox 的目标是帮助用户快速判断：

```text
1. 哪些策略值得继续研究。
2. 哪些策略可以直接丢弃。
3. 哪些策略需要暂时观察。
4. 哪些策略适合进入现有 Preset 生成流程。
5. 哪些策略存在明显信息缺失或实现风险。
```

---

### 5.4.2 页面内容

Research Inbox 展示：

```text
1. 策略标题
2. 来源平台
3. 来源链接
4. 策略摘要
5. AI 总评分
6. 研究价值评分
7. 可实现性评分
8. 风险评分
9. 适配度评分
10. 缺失信息
11. 风险提示
12. AI 推荐动作
13. 用户备注
```

---

### 5.4.3 用户操作

用户可以执行以下操作：

```text
1. Reject
   丢弃该 Strategy Idea。

2. Watch
   暂时保留，未来再看。

3. Generate Preset
   用户手动进入现有 Preset 生成流程。

4. Link to Existing Strategy
   关联到已有策略。

5. Add Note
   添加人工备注。

6. Mark Duplicate
   标记为重复策略。
```

---

### 5.4.4 Intent 处理原则

Intent 不需要独立页面。

Strategy Intent 可以继续作为 Preset 生成过程中的内部中间结构存在，但不需要成为用户单独操作页面。

用户的操作入口保持为：

```text
Research Inbox
    ↓
Generate Preset
```

系统内部如何从策略描述生成 intent，再从 intent 生成 preset，属于现有生成流程的一部分，不在本文档中重新设计。

---

## 5.5 回测结果 LLM 评估

回测执行属于现有功能，本文档不重新设计回测流程。

本方案只新增或强化回测完成后的 LLM 评估能力。

---

### 5.5.1 评估触发方式

回测完成后，用户可以手动触发 LLM 回测结果评估。

也可以配置为：

```text
回测完成后自动生成 LLM 评估报告
```

但该自动化只发生在“回测结果分析”这一步内部，不自动进入本地导入流程。

---

### 5.5.2 LLM 输入

LLM 回测评估需要输入：

```text
1. 策略基本信息
2. Preset 摘要
3. Workflow 摘要
4. 回测时间范围
5. 回测市场
6. 交易品种
7. 时间周期
8. 核心绩效指标
9. 交易明细摘要
10. 成本和滑点假设
11. 鲁棒性测试结果
12. 参数敏感性测试结果
13. 不同行情区间表现
```

---

### 5.5.3 LLM 评估内容

LLM 需要分析：

```text
1. 策略是否有初步研究价值。
2. 收益是否主要来自少数极端交易。
3. 最大回撤是否可接受。
4. 交易次数是否足够。
5. 平均单笔收益是否覆盖成本。
6. 策略是否对滑点过度敏感。
7. 策略是否存在明显过拟合。
8. 不同行情环境下表现是否稳定。
9. 是否适合进入本地 Paper 测试。
10. 需要人工关注哪些风险。
```

---

### 5.5.4 LLM 输出示例

```json
{
  "backtestEvaluationId": "bt_eval_001",
  "workflowId": "wf_001",
  "overallAssessment": "watch_candidate",
  "paperTestRecommendation": "recommended",
  "summary": "该策略在趋势行情中表现较好，但在震荡区间中回撤明显。",
  "strengths": [
    "交易逻辑清晰",
    "平均单笔收益可以覆盖成本",
    "在趋势行情中表现较稳定"
  ],
  "weaknesses": [
    "震荡行情中亏损集中",
    "对止损参数较敏感",
    "样本交易数量偏少"
  ],
  "risks": [
    "实盘滑点可能显著降低收益",
    "Paper 阶段需要重点观察交易频率和平均亏损"
  ],
  "suggestedNextStep": "可人工导入本地 SPEC 策略服务进行 Paper 测试，但应限制为 1 手，并观察至少 2 到 4 周。"
}
```

---

### 5.5.5 回测阶段结束条件

当以下内容完成后，云端 Studio 阶段结束：

```text
1. Strategy Idea 已整理。
2. AI 初步评估已完成。
3. 用户已按现有流程生成 Preset。
4. 用户已按现有流程生成 Workflow。
5. 用户已按现有流程完成回测。
6. LLM 回测评估已生成。
```

此时，云端 Studio 不自动进入本地部署。

用户需要人工决定：

```text
1. 是否忽略该策略。
2. 是否修改后重新回测。
3. 是否导出策略包。
4. 是否人工导入本地 SPEC 策略服务进行 Paper 运行。
```

---

# 6. 本地 SPEC 策略服务设计

## 6.1 本地环境目标

本地 SPEC 策略服务不是策略研究环境，而是 Paper 策略运行后的绩效评估环境。

本方案不重新设计以下既有能力：

```text
1. 策略包导入
2. 策略加载
3. Paper Account 运行
4. 行情订阅
5. 信号执行
6. 订单执行
7. 风控执行
8. Broker 连接
```

本地环境的新增重点是：

```text
1. Paper 策略绩效采集
2. Paper 策略定时评估
3. Backtest vs Paper 偏差分析
4. LLM 绩效解释
5. 日报、周报、月报
6. 策略处理建议
```

---

# 7. 本地绩效评估系统

## 7.1 设计重点

本地 SPEC 策略服务的重点不是自动研究策略，而是对已经运行的 Paper 策略进行持续绩效评估。

绩效评估系统需要回答以下问题：

```text
1. 策略是否按预期运行？
2. 策略 Paper 表现是否接近回测？
3. 策略是否存在执行问题？
4. 策略亏损是市场问题、参数问题还是执行问题？
5. 策略是否应该继续观察？
6. 策略是否应该暂停？
7. 策略是否应该优化？
8. 策略是否应该淘汰？
```

注意：

```text
系统只给建议，不自动做生命周期决策。
```

---

## 7.2 绩效采集

本地服务需要持续采集：

```text
1. 策略运行状态
2. 信号触发记录
3. 订单记录
4. 成交记录
5. 持仓记录
6. 已实现盈亏
7. 未实现盈亏
8. 手续费
9. 滑点
10. 延迟
11. 风控触发记录
12. 异常事件
```

---

### 7.2.1 信号维度

```text
1. signalId
2. strategyId
3. timestamp
4. symbol
5. timeframe
6. signalType
7. signalDirection
8. signalReason
9. expectedEntry
10. expectedStop
11. expectedTarget
```

---

### 7.2.2 订单维度

```text
1. orderId
2. strategyId
3. signalId
4. orderType
5. side
6. quantity
7. submittedPrice
8. filledPrice
9. orderStatus
10. rejectionReason
11. submitTime
12. fillTime
```

---

### 7.2.3 绩效维度

```text
1. date
2. strategyId
3. realizedPnL
4. unrealizedPnL
5. totalPnL
6. tradeCount
7. winRate
8. averageWin
9. averageLoss
10. expectancy
11. profitFactor
12. maxDrawdown
13. consecutiveLosses
14. averageSlippage
15. signalToOrderLatency
16. orderToFillLatency
```

---

## 7.3 定时评估

本地服务应定时生成绩效评估。

---

### 7.3.1 日评估

每日收盘后生成。

重点关注：

```text
1. 今日是否正常运行。
2. 今日是否有交易。
3. 今日 PnL。
4. 今日交易次数。
5. 今日是否触发风控。
6. 今日是否出现订单异常。
7. 今日表现是否明显偏离回测预期。
8. 明日是否建议继续观察。
```

---

### 7.3.2 周评估

每周生成。

重点关注：

```text
1. 本周收益。
2. 本周最大回撤。
3. 本周交易质量。
4. 本周信号质量。
5. 本周执行质量。
6. 与回测预期的偏差。
7. 是否建议暂停、优化或继续。
```

---

### 7.3.3 月评估

每月生成。

重点关注：

```text
1. 策略是否具备持续观察价值。
2. Paper 表现是否稳定。
3. 回测优势是否在 Paper 中延续。
4. 策略是否适合保留在策略池。
5. 是否需要优化参数或规则。
6. 是否应该淘汰。
```

---

## 7.4 Backtest vs Paper 偏差分析

这是本地绩效评估的核心。

系统需要比较：

```text
1. Paper 交易次数 vs 回测交易次数
2. Paper 胜率 vs 回测胜率
3. Paper 平均盈利 vs 回测平均盈利
4. Paper 平均亏损 vs 回测平均亏损
5. Paper Profit Factor vs 回测 Profit Factor
6. Paper 最大回撤 vs 回测最大回撤
7. Paper 滑点 vs 回测假设滑点
8. Paper 成本 vs 回测假设成本
9. Paper 信号频率 vs 回测信号频率
10. Paper 持仓时间 vs 回测持仓时间
```

---

### 7.4.1 偏差分类

偏差应分为：

```text
1. Market Drift
   市场状态变化导致表现偏离。

2. Execution Drift
   订单执行、滑点、延迟导致表现偏离。

3. Signal Drift
   实时信号触发频率与回测不一致。

4. Data Drift
   实时数据与历史数据口径不同。

5. Logic Drift
   本地运行逻辑与回测逻辑不一致。

6. Random Variation
   样本数量不足导致的正常波动。
```

---

## 7.5 LLM 绩效评估

本地服务可以定时调用 LLM 对绩效进行解释。

---

### 7.5.1 LLM 输入

```text
1. 策略 metadata
2. Preset 摘要
3. Workflow 摘要
4. 回测摘要
5. 最近一天 Paper 表现
6. 最近一周 Paper 表现
7. 最近一月 Paper 表现
8. 交易明细摘要
9. 异常事件
10. 风控触发记录
```

---

### 7.5.2 LLM 输出

```json
{
  "strategyId": "strategy_001",
  "period": "weekly",
  "statusAssessment": "continue_observation",
  "summary": "策略本周小幅盈利，交易次数接近回测预期，但平均盈利低于回测。",
  "positiveFindings": [
    "信号频率正常",
    "没有订单拒绝",
    "最大回撤低于回测压力区间"
  ],
  "negativeFindings": [
    "平均盈利低于回测",
    "滑点略高于回测假设"
  ],
  "driftAnalysis": {
    "primaryDriftType": "execution_drift",
    "details": "主要偏差来自成交滑点，而非信号逻辑失效。"
  },
  "recommendation": "continue",
  "manualActionsSuggested": [
    "继续观察一周",
    "检查 limit order 与 market order 的成交差异",
    "暂不优化参数"
  ]
}
```

---

### 7.5.3 策略处理建议

LLM 可以输出以下建议状态：

```text
continue_observation
- 策略表现正常，建议继续观察。

pause_suggested
- 策略出现异常或短期表现显著偏离，建议暂停。

optimize_suggested
- 策略逻辑仍有价值，但参数、过滤条件或执行方式需要优化。

retire_suggested
- 策略长期表现不佳，建议淘汰。

insufficient_data
- 样本不足，暂时不能判断。
```

注意：

```text
这些状态只是建议。
最终保留、暂停、优化、淘汰操作由用户人工执行。
```

---

# 8. 报告系统设计

## 8.1 云端 Studio 报告

云端 Studio 报告主要围绕策略研究和回测评估。

---

### 8.1.1 Strategy Ideas 日报

```text
1. 今日采集多少 Strategy Ideas。
2. 来源分布。
3. AI 评分分布。
4. 高分候选策略。
5. 被标记为重复的策略。
6. 被标记为低质量的策略。
7. 推荐用户查看的策略。
```

---

### 8.1.2 回测评估报告

```text
1. 策略基本信息。
2. 来源摘要。
3. Preset 摘要。
4. Workflow 摘要。
5. 回测时间段。
6. 核心绩效指标。
7. 鲁棒性测试。
8. 成本敏感性测试。
9. LLM 回测分析。
10. 是否建议进入本地 Paper 测试。
```

---

## 8.2 本地 SPEC 策略服务报告

本地报告是系统重点。

---

### 8.2.1 Paper 日报

```text
1. 今日运行策略列表。
2. 每个策略运行状态。
3. 每个策略今日交易次数。
4. 每个策略今日 PnL。
5. 当前持仓。
6. 是否触发风控。
7. 是否出现订单异常。
8. 是否出现数据异常。
9. 今日表现与回测预期对比。
10. 明日建议。
```

---

### 8.2.2 Paper 周报

```text
1. 本周策略排名。
2. 本周总 PnL。
3. 单策略 PnL。
4. 单策略最大回撤。
5. 单策略交易质量。
6. 单策略执行质量。
7. 回测 vs Paper 偏差。
8. LLM 策略解释。
9. 保留 / 暂停 / 优化 / 淘汰建议。
```

---

### 8.2.3 Paper 月报

```text
1. 月度策略池表现。
2. 新增策略数量。
3. 暂停策略数量。
4. 淘汰候选策略数量。
5. 最佳策略。
6. 最差策略。
7. 策略类型表现比较。
8. 来源质量比较。
9. 回测表现与 Paper 表现的一致性。
10. 下月策略研究建议。
```

---

# 9. 策略生命周期

## 9.1 云端 Studio 生命周期

```text
collected
    ↓
ai_evaluated
    ↓
in_research_inbox
    ↓
preset_generated
    ↓
workflow_generated
    ↓
backtest_completed
    ↓
backtest_evaluated
    ↓
export_ready
```

说明：

```text
preset_generated、workflow_generated、backtest_completed 属于现有流程状态。
本文档不重新设计这些流程，只将其纳入整体生命周期。
```

`export_ready` 表示云端 Studio 阶段已经完成。

是否进入本地 SPEC 策略服务，由用户人工决定。

---

## 9.2 本地 SPEC 策略生命周期

```text
imported
    ↓
paper_running
    ↓
paper_monitoring
    ↓
continue_observation / pause_suggested / optimize_suggested / retire_suggested
```

说明：

```text
imported 和 paper_running 属于现有流程状态。
本文档不重新设计导入和运行机制。
```

`continue_observation`、`pause_suggested`、`optimize_suggested`、`retire_suggested` 是系统建议状态。

实际保留、暂停、优化或淘汰，必须由用户人工操作。

---

# 10. 人工触发点与自动执行点

## 10.1 云端 Studio 人工触发点

```text
1. 从 Research Inbox 选择某个 Strategy Idea。
2. 点击 Generate Preset。
3. 保存或修改 Preset。
4. 点击 Generate Workflow。
5. 点击 Run Backtest。
6. 查看 LLM 回测评估。
7. 决定是否导出策略包。
8. 决定是否导入本地 SPEC 策略服务。
```

---

## 10.2 本地 SPEC 策略服务人工触发点

```text
1. 导入策略包。
2. 启用 Paper 策略。
3. 暂停策略。
4. 恢复策略。
5. 修改策略参数。
6. 淘汰策略。
7. 将策略标记为继续观察。
8. 将策略标记为优化候选。
```

---

## 10.3 自动执行点

系统自动执行：

```text
1. 定时抓取 Strategy Ideas。
2. 自动总结 Strategy Ideas。
3. 自动生成 AI 初步评估。
4. 自动评估回测结果。
5. 自动运行已启用的 Paper 策略。
6. 自动采集绩效。
7. 自动生成日报、周报、月报。
8. 自动检测异常。
9. 自动触发硬性风控保护。
```

注意：

```text
自动触发硬性风控保护属于安全机制。
它不等同于自动决定策略生命周期。
```

---

# 11. 数据模型

## 11.1 云端 Studio 数据模型

### strategy_sources

```text
source_id
source_type
title
url
author
published_at
collected_at
raw_content_ref
symbols_mentioned
timeframes_mentioned
rights_status
processing_status
```

---

### ai_evaluations

```text
evaluation_id
source_id
overall_score
research_value_score
clarity_score
implementability_score
risk_score
overfitting_risk_score
source_reliability_score
studio_compatibility_score
recommended_action
strategy_summary
key_logic
missing_information
risk_warnings
reasoning_summary
created_at
```

---

### strategy_presets

```text
preset_id
source_id
evaluation_id
name
description
market_config
signal_config
entry_config
exit_config
risk_config
ee_config
order_config
simulation_config
assumptions
missing_information
created_at
updated_at
```

说明：

```text
strategy_presets 是现有 Preset 流程的数据承载对象。
本文档不重新设计 Preset 生成逻辑。
```

---

### workflows

```text
workflow_id
preset_id
source_id
workflow_status
validation_result
runtime_specs
simulation_specs
created_at
updated_at
```

说明：

```text
workflows 是现有 Workflow 流程的数据承载对象。
本文档不重新设计 Workflow 生成逻辑。
```

---

### backtest_runs

```text
backtest_id
workflow_id
preset_id
test_type
start_time
end_time
net_profit
profit_factor
win_rate
average_trade
max_drawdown
trade_count
expectancy
robustness_score
cost_sensitivity_score
created_at
```

说明：

```text
backtest_runs 是现有回测流程的数据结果。
本文档只新增基于 backtest_runs 的 LLM 评估能力。
```

---

### backtest_evaluations

```text
evaluation_id
backtest_id
workflow_id
overall_assessment
paper_test_recommendation
strengths
weaknesses
risks
suggested_next_step
created_at
```

---

## 11.2 本地 SPEC 策略服务数据模型

### local_strategy_packages

```text
package_id
workflow_id
preset_id
source_id
imported_at
import_status
backtest_summary
llm_backtest_evaluation
```

说明：

```text
local_strategy_packages 只记录导入结果和回测摘要。
具体导入机制属于现有功能，不在本文档中设计。
```

---

### local_strategies

```text
strategy_id
package_id
name
symbol
timeframe
status
paper_only
live_trading_enabled
created_at
updated_at
```

---

### strategy_runtime_events

```text
event_id
strategy_id
event_type
timestamp
message
severity
metadata
```

---

### strategy_signals

```text
signal_id
strategy_id
timestamp
symbol
timeframe
direction
reason
expected_entry
expected_stop
expected_target
```

---

### strategy_orders

```text
order_id
strategy_id
signal_id
timestamp
side
quantity
order_type
submitted_price
filled_price
status
rejection_reason
```

---

### strategy_trades

```text
trade_id
strategy_id
entry_time
exit_time
entry_price
exit_price
quantity
realized_pnl
commission
slippage
exit_reason
```

---

### strategy_daily_performance

```text
performance_id
strategy_id
date
realized_pnl
unrealized_pnl
total_pnl
trade_count
win_rate
average_win
average_loss
profit_factor
max_drawdown
average_slippage
order_rejections
kill_switch_events
```

---

### strategy_performance_reports

```text
report_id
strategy_id
period_type
period_start
period_end
summary
drift_analysis
recommendation
manual_actions_suggested
created_at
```

---

# 12. 页面设计

## 12.1 云端 Studio 页面

### 12.1.1 Strategy Ideas / Research Inbox 页面

用于查看自动抓取和 AI 总结后的 Strategy Ideas。

包含：

```text
1. 来源列表
2. 策略摘要
3. AI 评分
4. 推荐动作
5. 风险提示
6. 缺失信息
7. Generate Preset 按钮
8. Reject / Watch 按钮
```

---

### 12.1.2 Backtest Evaluation 页面或模块

该模块附属于现有 Backtest 页面，不单独替代现有回测功能。

包含：

```text
1. 回测指标摘要
2. LLM 总结
3. 优势分析
4. 弱点分析
5. 过拟合风险
6. 成本敏感性分析
7. 是否建议进入 Paper 测试
8. 人工下一步建议
```

---

### 12.1.3 不新增的页面

以下页面或流程属于现有功能，不在本文档中新增设计：

```text
1. 独立 Intent 页面
2. Preset 生成页面
3. Workflow 生成页面
4. Backtest 执行页面
```

其中：

```text
Intent 只作为 Preset 生成过程中的内部结构存在。
不需要用户单独进入 Intent 页面。
```

---

## 12.2 本地 SPEC 策略服务页面

### 12.2.1 Paper Strategies 页面

用于查看当前 Paper 策略。

包含：

```text
1. 策略列表
2. 运行状态
3. 今日 PnL
4. 本周 PnL
5. 当前持仓
6. 今日交易次数
7. 风控状态
8. 系统建议状态
9. Pause / Resume / Retire 操作
```

---

### 12.2.2 Strategy Detail 页面

用于查看单个策略详情。

包含：

```text
1. 策略 metadata
2. 来源摘要
3. Preset 摘要
4. 回测摘要
5. 当前运行状态
6. 信号记录
7. 订单记录
8. 成交记录
9. 日绩效
10. 周绩效
11. LLM 绩效分析
12. 人工操作按钮
```

---

### 12.2.3 Performance Reports 页面

用于查看日报、周报、月报。

包含：

```text
1. Daily Report
2. Weekly Report
3. Monthly Report
4. Strategy Ranking
5. Drift Analysis
6. Recommendations
```

---

# 13. 推荐默认配置

## 13.1 Strategy Ideas 采集配置

```text
采集频率：每日 1 次
来源：Reddit / YouTube / TradingView / GitHub
去重：开启
AI 总结：开启
AI 初步评估：开启
自动进入 Preset：关闭
```

---

## 13.2 AI 初步评估阈值

```text
overallScore < 40
- reject 建议

40 <= overallScore < 60
- watch 建议

60 <= overallScore < 75
- review 建议

overallScore >= 75
- high priority review 建议
```

注意：

```text
AI 只给建议，不自动触发下一步。
```

---

## 13.3 回测评估建议阈值

```text
profitFactor >= 1.2
tradeCount >= 50
averageTrade > estimatedCost
maxDrawdown within limit
robustnessScore >= 60
costSensitivityResult != fail
```

注意：

```text
回测门槛只是建议。
是否导入本地 Paper，由用户决定。
```

---

## 13.4 本地 Paper 绩效评估默认周期

```text
日报：每个交易日收盘后
周报：每周最后一个交易日收盘后
月报：每月最后一个交易日收盘后
```

---

# 14. 关键风险与应对

## 14.1 LLM 误解策略

风险：

```text
LLM 可能错误理解策略来源。
```

应对：

```text
1. 保留来源链接和摘要。
2. 在 AI Evaluation 中显示 assumptions 和 missingInformation。
3. 用户进入 Preset 生成前可人工判断。
4. 回测结果由 LLM 再次评估。
5. Paper 运行阶段继续观察真实表现。
```

---

## 14.2 网络策略质量低

风险：

```text
外部来源中大量策略可能是低质量、营销或过拟合内容。
```

应对：

```text
1. Strategy Ideas 先经过 AI 初步评估。
2. Research Inbox 展示评分和风险。
3. 用户人工选择是否进入现有 Preset 流程。
4. 回测过滤明显无效策略。
5. Paper 阶段观察真实表现。
```

---

## 14.3 回测表现与 Paper 表现不一致

风险：

```text
历史回测表现好，但 Paper 运行表现差。
```

应对：

```text
1. 本地绩效系统重点分析 Backtest vs Paper 偏差。
2. 记录滑点、延迟和订单异常。
3. 区分市场偏差、执行偏差、信号偏差和逻辑偏差。
4. LLM 周报和月报给出解释。
5. 最终由用户决定是否暂停、优化或淘汰。
```

---

## 14.4 策略数量过多

风险：

```text
Strategy Ideas 自动采集后数量过多，用户难以处理。
```

应对：

```text
1. Research Inbox 按评分排序。
2. 支持筛选来源、品种、周期和评分。
3. 支持重复策略合并。
4. 支持 Watch / Reject。
5. 只让用户处理高价值候选。
```

---

## 14.5 本地 Paper 环境异常

风险：

```text
Broker 断线、行情中断、订单拒绝或本地服务异常。
```

应对：

```text
1. 本地服务继续沿用现有风控和异常保护机制。
2. 绩效报告中记录异常事件。
3. LLM 绩效评估区分策略问题和执行环境问题。
4. 用户根据报告决定是否暂停、恢复或优化策略。
```

---

# 15. MVP 实施方案

## Phase 1：Strategy Ideas 自动采集与 AI 总结

目标：

```text
1. 定时采集 Reddit / YouTube / TradingView / GitHub 策略 idea。
2. 自动去重。
3. 自动总结。
4. 自动 AI 初步评估。
5. 在 Research Inbox 展示。
```

交付物：

```text
1. strategy_sources
2. ai_evaluations
3. Research Inbox 页面
```

---

## Phase 2：Research Inbox 筛选辅助

目标：

```text
1. 用户从 Research Inbox 查看高价值策略。
2. 用户可 Reject / Watch / Generate Preset。
3. 系统保留 AI 评分、摘要、风险提示和缺失信息。
```

交付物：

```text
1. Research Inbox 筛选能力
2. Strategy Idea 详情
3. 用户备注
4. 重复策略标记
```

---

## Phase 3：回测结果 LLM 评估

目标：

```text
1. 用户按现有流程完成回测。
2. 系统读取回测结果。
3. LLM 自动生成回测评估。
4. 给出是否建议进入本地 Paper 的参考意见。
```

交付物：

```text
1. backtest_evaluations
2. LLM 回测评估模块
3. Paper Test Recommendation
```

---

## Phase 4：本地 Paper 绩效采集与报告

目标：

```text
1. 用户按现有流程导入并运行 Paper 策略。
2. 本地服务采集策略运行绩效。
3. 系统生成 Paper 日报。
4. 系统生成 Paper 周报。
5. 系统生成 Paper 月报。
```

交付物：

```text
1. strategy_daily_performance
2. strategy_performance_reports
3. Paper Daily Report
4. Paper Weekly Report
5. Paper Monthly Report
```

---

## Phase 5：Backtest vs Paper 偏差分析与策略建议

目标：

```text
1. 自动比较回测和 Paper 表现。
2. 自动识别偏差类型。
3. LLM 解释策略表现。
4. 给出保留 / 暂停 / 优化 / 淘汰建议。
5. 用户人工执行最终操作。
```

交付物：

```text
1. Drift Analysis
2. LLM Performance Evaluation
3. Strategy Recommendation
4. Manual Action Suggestions
```

---

# 16. 最终系统形态

成熟后的系统形态如下：

```text
云端 Studio 每天自动收集和总结 Strategy Ideas；
LLM 自动给出策略研究价值评估；
用户只需要查看高价值候选；
用户按现有流程手动触发 Preset、Workflow 和回测；
LLM 自动分析回测结果；
用户决定是否导入本地 SPEC 策略服务；
本地 Paper 策略按现有流程自动运行；
系统定时生成绩效报告；
LLM 分析策略真实运行效果；
用户决定策略保留、暂停、优化或淘汰。
```

---

# 17. 一句话总结

该系统不是全自动策略生产线，而是基于现有 Algo Trader 流程的“分阶段自动化策略研究与 Paper 绩效评估系统”：云端 Studio 负责自动发现和评估 Strategy Ideas，并在回测后提供 LLM 分析；本地 SPEC 策略服务负责对人工导入并运行的 Paper 策略进行持续绩效评估和报告生成；每一步内部自动化，但关键阶段之间始终由用户人工触发和决策。
