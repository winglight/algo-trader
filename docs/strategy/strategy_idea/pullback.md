可以把附图中的逻辑整理成一个非常明确、可以直接回测的 **Second Pullback Bull Flag Continuation（第二次回撤多头延续）** 策略。

我对附图2的理解是：

- 1）**Doesn't retrace 50%**
- 2）**Volume higher + Green Candle** —— should 条件
- 3）**Doesn't break below VWAP**
- 4）**Doesn't break below 9 EMA**
- 5）**Doesn't have Topping Tail**

其中 1/3/4/5 是硬性排除条件；第2条里的绿色K线实际上已经由你的入场定义强制要求，因此真正的“should”主要是 **反弹K线最好伴随放量**。

---

# 一、策略核心逻辑

这是一个典型的：

**强势上涨 → 第一次浅回撤 → 再创新高/继续上涨 → 第二次浅回撤 → 第二次回撤后的第一根有效反弹绿K收盘做多**

逻辑上不是去买第一次 pullback，而是：

> **第一次 pullback 用来验证趋势质量，第二次 pullback 才交易。**

这样做的优势是减少“第一波上涨其实只是瞬时冲高”的假突破交易。

---

# 二、基础指标

建议先使用：

- Timeframe：**5m**
- EMA：`EMA(close, 9)`
- VWAP：Session VWAP
- ATR：`ATR(14)`
- Volume SMA：`SMA(volume, 20)`

这个策略天然更适合日内，因为 VWAP 是核心条件。

比较适合：

- 高流动性美股
- SPY / QQQ
- ES / MES
- NQ / MNQ

---

# 三、首先定义什么叫一个有效上涨波段

为了避免“pullback”变成主观识别，必须先定义 impulse leg。

假设：

- `L0` = 上涨启动前 swing low
- `H1` = 第一波上涨 swing high

要求第一波上涨至少：

\[
H1-L0 \ge 1.0 \times ATR(14)
\]

并且：

```text
Close > EMA9
Close > VWAP
EMA9 slope > 0
```

EMA9 slope 可以定义：

\[
EMA9_t > EMA9_{t-3}
\]

这里不是额外增加交易过滤器，而是为了量化“这是 Bull Flag，而不是横盘里的随机波动”。

---

# 四、第一次 Pullback

第一次 pullback **不交易**。

设：

- 第一波高点 = `H1`
- 第一次 pullback 最低点 = `L1`

### 条件1：Doesn't retrace 50%

计算：

\[
Retracement_1 =
\frac{H1-L1}{H1-L0}
\]

要求：

\[
Retracement_1 < 0.50
\]

也就是：

> 回撤不能吃掉前一轮上涨的50%以上。

例如：

上涨：

```text
100 → 110
```

上涨幅度：

```text
10
```

那么 pullback 最低不能低于：

```text
105
```

---

# 五、第一次 Pullback 还必须保持趋势结构

整个第一次 pullback：

```text
Close >= VWAP
```

以及：

```text
Close >= EMA9
```

建议这里使用 **close，而不是 low**。

也就是说：

> wick 可以短暂刺穿 EMA9/VWAP，但不能收盘跌破。

否则如果要求：

```text
Low >= EMA9
```

实际回测很可能会过滤掉大量正常的健康回撤。

---

# 六、必须出现第二次上涨

第一次 pullback 后，价格重新向上。

为了明确区分“第二次 pullback”，建议要求：

```text
Close > H1
```

也就是至少出现一次真正的 continuation。

形成：

```text
L0
 ↑
H1
 ↓
L1      ← Pullback #1
 ↑
H2      ← continuation / 新高
 ↓
L2      ← Pullback #2
```

其中：

```text
H2 > H1
```

然后我们才开始寻找第二次 pullback。

---

# 七、第二次 Pullback —— 真正的交易 Setup

前一个上涨波段现在变成：

```text
L1 → H2
```

第二次回撤最低点：

```text
L2
```

## 硬条件①：回撤不得达到50%

计算：

\[
Retracement_2 =
\frac{H2-L2}{H2-L1}
\]

要求：

\[
Retracement_2 < 0.50
\]

例如：

```text
L1 = 105
H2 = 112

上涨 = 7
```

50%位置：

```text
108.5
```

因此：

```text
L2 > 108.5
```

才是有效 second pullback。

---

# 八、硬条件②：Doesn't break below VWAP

第二次 pullback 的所有 candle：

\[
Close_i \ge VWAP_i
\]

如果出现：

```text
Close < VWAP
```

整个 setup 作废。

不是等待它重新站回 VWAP 再做。

也就是说状态直接：

```text
SECOND_PULLBACK
      ↓
Close < VWAP
      ↓
INVALID
```

这是很重要的，因为这能避免把：

> bullish continuation

误判成：

> VWAP mean-reversion / trend reversal。

---

# 九、硬条件③：Doesn't break below 9 EMA

同样：

\[
Close_i \ge EMA9_i
\]

只要第二次 pullback 中任何一根：

```text
Close < EMA9
```

setup 作废。

因此实际上要求：

\[
Close_i \ge \max(EMA9_i,VWAP_i)
\]

这会筛选出非常强的趋势。

---

# 十、寻找第二次回撤后的反弹 Green Candle

这是你的实际触发 candle。

定义为：

\[
Close_t > Open_t
\]

同时建议至少：

\[
Close_t > Close_{t-1}
\]

避免这种很弱的所谓绿K：

```text
previous close = 100

current:
open  = 98
close = 99
```

虽然它是 green candle，但价格实际上仍然下降。

因此我会正式定义 rebound candle 为：

```text
Close > Open
AND
Close > Previous Close
```

---

# 十一、硬条件④：Doesn't have Topping Tail

这里对应附图2的：

> Doesn't have topping tail

也就是反弹K线不能出现明显长上影线。

定义：

```text
upper_wick =
High - max(Open, Close)

range =
High - Low
```

要求：

\[
\frac{UpperWick}{Range} \le 0.25
\]

也就是说：

> 上影线最多占整根K线25%。

同时可以要求 close 位于 candle 较高位置：

\[
\frac{Close-Low}{High-Low} \ge 0.65
\]

这样得到的绿色K线应该类似：

```text
      │
   ████
   ████
   ████
   ████
     │
```

而不能是：

```text
      │
      │
      │
   ████
   ████
```

后者说明上涨过程中出现明显卖压。

---

# 十二、Volume 条件——Should，而不是 Must

这正是附图1强调的部分。

第二次 pullback 结束时：

```text
小成交量回撤
        ↓
绿色反弹K
        ↓
成交量重新增加
```

最简单的量化方式：

\[
Volume_t > Volume_{t-1}
\]

我更建议使用：

\[
Volume_t >
AverageVolume(Pullback2)
\]

更强版本可以设成：

\[
Volume_t \ge 1.2 \times AverageVolume(Pullback2)
\]

例如：

```text
PB2 volume：

1000
800
650
700

rebound green candle：

1100
```

这是比较理想的。

### 但按照你的要求，它不是硬条件

所以：

```text
volume_confirm = true / false
```

而不是：

```text
volume_confirm == true 才允许交易
```

可以在以后回测时直接比较：

```text
A版本：忽略 volume

B版本：volume > previous volume

C版本：volume > pullback avg

D版本：volume > 1.2 × pullback avg
```

看哪个真实 expectancy 更好。

---

# 十三、最终入场条件

整个规则可以浓缩成：

```text
Long Entry

1. 已经识别 bullish impulse

2. 已完成 Pullback #1：
   retracement < 50%
   no close below VWAP
   no close below EMA9

3. Pullback #1 后重新上涨：
   H2 > H1

4. 出现 Pullback #2

5. Pullback #2：
   retracement < 50%
   no close below VWAP
   no close below EMA9

6. 出现 rebound candle：
   Close > Open
   Close > Previous Close

7. Rebound candle：
   upper_wick / range <= 25%

8. 在 rebound green candle CLOSE 开多

Soft confirmation：
   Volume > previous volume
   或
   Volume > average volume of Pullback #2
```

也就是：

> **第二次健康浅回撤 + 趋势结构始终未被破坏 + 无明显上方卖压 + 绿色反弹K收盘入场。**

---

# 十四、可以进一步写成非常明确的布尔条件

核心 entry 可以表达成：

```text
is_second_pullback
AND retracement_2 < 0.50
AND min_pullback_close >= VWAP
AND min_pullback_close >= EMA9
AND close > open
AND close > close[1]
AND upper_wick_ratio <= 0.25
```

然后：

```text
volume_confirm =
volume > volume[1]
AND
volume > avg_pullback_volume
```

最终：

```text
ENTRY =
hard_conditions == true
```

而：

```text
HIGH_QUALITY_ENTRY =
hard_conditions == true
AND volume_confirm == true
```

我非常建议回测时同时保留这两个版本。

---

# 十五、止损怎么设置

虽然图片没有给 exit，但如果没有 exit 就无法真正评价绩效。

这个策略最自然的结构止损位置就是：

> **第二次 Pullback Low。**

定义：

\[
Stop =
L2 - 0.1 \times ATR(14)
\]

例如：

```text
Entry = 110
PB2 Low = 108.8
ATR = 1

Stop = 108.7
```

Risk：

```text
1.3
```

这个止损非常符合策略本身的逻辑：

一旦第二次回撤 low 被跌破，原来的 bull flag 结构已经不成立。

---

# 十六、止盈我更建议用“前高 + Runner”

第一目标：

```text
TP1 = H2
```

也就是回测前高。

例如：

```text
        H2 ← TP1
       /  \
      /    \
     /      L2
             \
              Entry
```

突破 H2 后保留一部分 runner。

Runner 可以采用：

```text
Close < EMA9
```

退出。

或者：

```text
2R
```

退出。

比较实用的组合是：

```text
50% → previous high H2

50% → 2R / EMA9 trailing
```

这样非常符合 bull flag 的收益结构。

---

# 十七、这个策略最大的优势

我认为它是一个**值得正式回测的策略想法**，而不只是一个技术分析图形。

原因首先在于所有条件都可以做到：

- bar close 确认
- 不需要未来数据
- 不 repaint
- 没有主观画线
- VWAP / EMA / Volume 数据非常容易获得
- pullback depth 可以数学计算
- topping tail 可以数学计算
- 第二次 pullback 可以写成状态机

所以从工程实现角度：

> **可行性很高。**

---

# 十八、它的市场逻辑也是成立的

背后的市场结构其实很合理。

第一波：

```text
强势买盘推动价格上涨
```

第一次 pullback：

```text
获利盘出现
但卖盘不足以破坏趋势
```

继续上涨：

```text
证明第一次 pullback 只是利润兑现
```

第二次 pullback：

```text
再次出现利润兑现
```

但是：

```text
<50% retracement
> VWAP
> EMA9
```

说明：

> 卖方依然无法真正控制价格。

随后出现：

```text
Green Candle
+
Volume Expansion
+
No Topping Tail
```

相当于看到：

> 买方重新主动进场。

因此它不是纯粹“看到绿色K就买”，而是：

**Structure → Pullback → Structure Confirmation → Pullback → Demand Return**

这个逻辑是比较完整的。

---

# 十九、我认为最有价值的是“第二次 Pullback”

这是整个策略最值得研究的地方。

如果买第一次 pullback：

```text
Impulse
   ↓
PB1 → BUY
```

你并不知道：

> 前面的 impulse 究竟是真趋势还是一次短暂 spike。

但是第二次 pullback 意味着市场已经完成：

```text
Impulse
   ↓
PB1
   ↑
Continuation
   ↓
PB2
```

市场已经两次证明：

> sellers 没能逆转趋势。

因此 **false positive 理论上会减少**。

代价则是：

> Entry 更晚。

这就是这个策略最大的 trade-off。

---

# 二十、它也有一个明显问题：第二次回撤已经比较晚

Bull Flag 的 edge 通常会随着趋势推进逐渐下降。

例如：

```text
Impulse
PB1        ← 非常早
Impulse
PB2        ← 你的 entry
Impulse
PB3
PB4
```

越靠后：

- 趋势越 mature
- 获利盘越多
- mean reversion 风险越大
- 距 VWAP 越远
- 出现 exhaustion 的概率越高

因此我不会建议继续做：

```text
PB3 / PB4 / PB5
```

反而：

> **明确只允许第二次 pullback，是一个很合理的限制。**

---

# 二十一、9EMA + VWAP 这个过滤器非常强，但可能过强

这是我最想通过回测确认的一点。

你同时要求：

```text
Close >= EMA9
AND
Close >= VWAP
```

那么会筛掉大量：

```text
健康趋势
→ pullback 穿EMA9
→ 但很快恢复
```

特别是 1m。

所以预计：

### 好处

```text
交易次数 ↓
胜率 ↑
平均 setup quality ↑
```

### 坏处

```text
错过大量正常趋势 ↓
sample size ↓
```

这也是为什么我建议首先用 **5m** 回测。

在 1m 上：

> EMA9 太容易被噪声击穿。

---

# 二十二、Volume 条件不要直接设成硬过滤器

这里我反而赞同附图里的 **should** 而不是 **must**。

原因是日内成交量有非常强的 time-of-day effect：

```text
09:30    巨大
10:30    降低
12:00    很低
15:30    增加
```

因此单纯：

```text
volume > SMA20
```

不一定代表真的“放量”。

最值得回测的其实是：

\[
Volume_{entry}
/
MeanVolume_{pullback}
\]

我预计它会比：

```text
volume > SMA20
```

更有效。

---

# 二十三、可能的绩效

这里需要明确区分：

**下面不是这个策略已经取得的回测结果，而是根据其结构给出的研究预期。**

这个策略不是我会期待：

```text
70% win rate
3 PF
```

这种类型。

它更可能是一种：

> **中等胜率 + 盈亏比产生正 expectancy**

的 trend continuation strategy。

如果采用：

```text
Loss = 1R
Average Win = 1.5R
```

那么盈亏平衡胜率只有：

\[
\frac{1}{1+1.5}=40\%
\]

假设实际：

| Win Rate | Avg Win | Avg Loss | Expectancy |
|---:|---:|---:|---:|
| 40% | 1.5R | 1R | 0R |
| 45% | 1.5R | 1R | +0.125R |
| 50% | 1.5R | 1R | +0.25R |
| 55% | 1.5R | 1R | +0.375R |

所以即使最终：

```text
Win Rate ≈ 45%
```

只要能稳定获得：

```text
Average win ≈ 1.5R
```

策略依然可能具有不错的 edge。

---

# 二十四、我对实际回测结果的预期

如果在 **高流动性品种 + 5m + 合理交易时段** 使用，我认为一个真正值得继续研究的结果大概应该达到：

```text
Win Rate：
45–60%

Profit Factor：
> 1.30

较好：
1.4–1.7

Average Trade：
> 0.15R

更理想：
> 0.20R
```

这里不是预测一定能达到，而是：

> **如果回测连这个区间都明显达不到，我不会继续优化这个策略。**

因为这种非常简单的 price action 策略，如果基础版本 PF 只有：

```text
1.02 / 1.08 / 1.12
```

再不停叠过滤器通常只会走向 overfitting。

---

# 二十五、最可能赚钱与最可能亏钱的环境

### 最适合

```text
明显趋势日
+
价格位于VWAP上方
+
EMA9明显上升
+
第一次上涨具有动量
+
pullback成交量萎缩
+
rebound成交量扩张
```

这种行情非常适合它。

### 最差

典型：

```text
VWAP附近来回震荡
```

表现可能是：

```text
↑
↓
↑
↓
↑
↓
```

不断形成“看起来像 pullback”的结构。

所以：

> **最大的敌人不是方向判断错误，而是把 range 当成 trend。**

---

# 二十六、我建议第一版不要继续增加十几个指标

第一版只保留附图真正表达的思想：

**结构**

```text
Bull impulse
→ PB1
→ continuation
→ PB2
```

**Hard filters**

```text
Retracement < 50%
Above VWAP
Above EMA9
No topping tail
```

**Trigger**

```text
PB2 first valid green rebound candle close
```

**Soft confirmation**

```text
Volume expansion
```

这已经足够形成一个非常完整的策略。

---

## 综合评价

我的评价大概是：

| 项目 | 评价 |
|---|---|
| 市场逻辑 | **8/10** |
| 可量化程度 | **9/10** |
| 自动化实现 | **9/10** |
| 抗 repaint | **很好** |
| 交易频率 | 中低 |
| 对震荡市场敏感 | **较高** |
| 参数过拟合风险 | 中等 |
| 值不值得回测 | **非常值得** |

我尤其喜欢两个设计：

**第一，等到第二次 pullback 才交易。**

它实际上是在用第一次 pullback + continuation 做一次市场自身的 confirmation。

**第二，把成交量设成 should 而不是 must。**

成交量确实可以帮助判断 pullback 是否属于卖压衰竭，但硬编码成绝对阈值反而很容易过拟合。

如果让我给它一个最简洁的定义，就是：

> **在明确的 intraday uptrend 中，等待第一次浅回撤成功并创出新高；第二次回撤不得超过前一 impulse 的50%，全过程不能收盘跌破 VWAP 或 EMA9。当第二次回撤后出现无明显上影线的反弹绿K时，于该K线收盘做多；反弹K线成交量高于回撤成交量属于高质量确认。**

这个版本已经足够直接转成 Strategy Studio 的 signal rule / 状态机，并进行系统化回测。
