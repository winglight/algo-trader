# Liquidity Strategy（流动性策略）模块设计与 Momentum 结合方案

> 适用场景：指数期货（MNQ / NQ / ES）
>
> 核心周期：**1m K 线用于结构识别与进场，1h K 线用于趋势环境（Momentum）**

---

## 一、Liquidity Strategy 的核心定义

### 1.1 一句话定义

**Liquidity Strategy 的核心不是预测趋势，而是识别“市场为获取流动性而制造的价格行为”，并在流动性被清扫后，顺着机构真实意图入场。**

市场中的大部分价格波动，本质上是在完成两件事：

1. 吸引散户在“看起来合理”的位置进场（Inducement）
2. 扫掉这些位置集中的止损 / 挂单（Liquidity Sweep）

只有在这两步完成之后，价格才会进入真正的推动阶段（Displacement）。

---

### 1.2 什么是「流动性（Liquidity）」

在可交易层面，流动性≈**大量可预测、集中存在的对手盘**，主要来源包括：

* 等高 / 等低（Equal High / Equal Low）
* 前高 / 前低（swing high / low）
* 区间上下沿
* 开盘区间（Opening Range）上下限
* VWAP 附近
* 明显整数位（心理价位）

Liquidity Strategy 的基本假设是：

> **价格会被主动推动至这些位置，以完成建仓或平仓。**

---

## 二、Liquidity Strategy 的核心结构

### 2.1 EQH / EQL（等高 / 等低）—— 流动性池

**定义**：

在最近一段时间内，价格多次触及“几乎相同”的高点或低点，形成止损密集区。

**作用**：

* 明确指出“散户止损可能集中在哪”
* 是后续 Sweep（清扫）的目标

---

### 2.2 Liquidity Sweep（流动性清扫）

**定义**：

价格短暂突破 EQH / EQL / 前高前低，随后在极短时间内被拉回。

* 向上扫 → Buy-side Liquidity Sweep（BSL）
* 向下扫 → Sell-side Liquidity Sweep（SSL）

关键点：

* 突破本身并不是信号
* **突破 + 快速失败** 才是信号

---

### 2.3 Displacement（位移 / 机构推动）

**定义**：

在流动性被清扫之后，出现明显强于常态的方向性推动，通常表现为：

* 实体明显放大的 K 线
* 连续单方向推进
* 打破短期结构

Displacement 是 Liquidity Strategy 中**唯一允许进场的前置条件**。

---

### 2.4 Entry Zone（回踩入场区）

机构推动之后，价格通常会回踩至“公平成交区”完成补仓，常见形式：

* 位移段的 50%（MID）
* Fair Value Gap（FVG）
* Order Block（进阶）

---

## 三、Liquidity Strategy 的计算方法（1m K 线）

### 3.1 输入数据

* 1m OHLCV
* ATR(14)
* Session 信息（RTH / ETH）

---

### 3.2 EQH / EQL 计算

**参数建议（MNQ）**：

* 回看窗口：80–200 根 1m
* 价格容差：2–4 ticks

**判定逻辑**：

* 在窗口内寻找 swing high / low
* 若 ≥2 个高点（或低点）落在同一价格带（±容差）
* 则定义为 EQH / EQL

---

### 3.3 Liquidity Sweep 判定

**以 Sell-side Liquidity Sweep（扫低）为例**：

满足以下条件：

1. 当前最低价 < EQL − min_penetration
2. 在 `max_reclaim_bars` 内，收盘价重新回到 EQL 之上

**参数建议**：

* min_penetration：2–6 ticks
* max_reclaim_bars：1–3 根

---

### 3.4 Displacement 判定

Displacement 必须发生在 Sweep 之后。

**定量标准（至少满足其一）**：

* 实体大小 ≥ ATR × 0.8–1.2
* 单根或连续 K 线打破最近微结构（如前 N 根高 / 低）

输出方向：

* 向上位移 → LONG
* 向下位移 → SHORT

---

### 3.5 Entry Zone 生成

优先级建议：

1. 位移段 50%（MID）—— MVP 首选
2. Fair Value Gap（FVG）
3. Order Block（进阶）

同时生成：

* invalidate_level（通常为 sweep 极值）

---

## 四、Liquidity 模块的输出指标定义

```json
{
  "trade_bias": "LONG | SHORT | NONE",
  "entry_zone": {"low": 0, "high": 0},
  "invalidate_level": 0,
  "confidence": 0.0
}
```

### 4.1 trade_bias

表示 **在当前时刻，Liquidity 结构给出的唯一允许方向**。

* LONG：完成扫低 + 上行位移
* SHORT：完成扫高 + 下行位移
* NONE：结构不完整，禁止交易

---

### 4.2 entry_zone

价格回踩后允许尝试进场的区间。

* 价格未回踩到该区间 → 不追价
* 进入区间后才允许触发执行逻辑

---

### 4.3 invalidate_level

Liquidity 结构失效点，一般为：

* LONG：Sweep 最低点下方
* SHORT：Sweep 最高点上方

---

### 4.4 confidence（结构可信度）

建议由以下因素加权计算：

* EQH / EQL 触及次数
* Sweep 的 penetration 与 reclaim 速度
* Displacement 实体强度
* 是否发生在 RTH 黄金时段

范围：0–1，用于仓位或是否执行过滤。

---

## 五、与 Momentum 策略的结合方式

### 5.1 Momentum 策略在组合中的角色

Momentum（1h K 线）负责回答：

> **“当前市场是否具备顺势交易的环境？主要方向是什么？”**

输出示例：

* momentum_bias = LONG / SHORT / NEUTRAL

Momentum **不负责具体进场点**。

---

### 5.2 修改前 vs 修改后

#### 原始 Momentum 流程（简化）

1. 1h 判断趋势方向
2. 1m / 5m 出现动量 → 直接进场

**问题**：

* 容易在流动性扫荡中追价
* 假突破 / 假动量亏损多

---

#### 结合 Liquidity 后的 Momentum 流程

1. **1h Momentum 判断大方向（交易许可）**
2. **1m Liquidity 模块判断是否存在可交易结构**
3. 只有当两者方向一致时，才允许执行

---

### 5.3 方向协同规则（关键）

| Momentum | Liquidity | 结果           |
| -------- | --------- | ------------ |
| LONG     | LONG      | ✅ 允许交易       |
| LONG     | NONE      | ❌ 等待         |
| LONG     | SHORT     | ❌ 过滤（很可能是扫高） |
| NEUTRAL  | LONG      | ⚠️ 可降仓位      |

---

## 六、最终策略执行流程（完整）

### Step 0：时间过滤

* 仅在 RTH 核心时段启用（如开盘后 30–120 分钟）

---

### Step 1：Momentum 环境判断（1h）

* 输出：momentum_bias
* 若为 NEUTRAL → 降频或不交易

---

### Step 2：Liquidity 模块实时更新（1m）

* 识别 EQH / EQL
* 检测 Sweep
* 确认 Displacement
* 生成 entry_zone / invalidate_level

---

### Step 3：方向一致性校验

```text
if momentum_bias != liquidity.trade_bias:
    skip
```

---

### Step 4：等待回踩入场

* 价格进入 entry_zone
* 允许触发执行条件（限价 / 确认型市价）

---

### Step 5：风控与退出

* 止损：invalidate_level
* 目标：

  * 对侧流动性池
  * 或 Momentum 的固定 R 倍

---

## 七、核心总结

* Momentum 决定 **“做不做、做哪边”**
* Liquidity 决定 **“什么时候做、怎么做、哪里错”**

> **Liquidity Strategy 不是替代 Momentum，而是让 Momentum 不再被假动量收割。**
