This is an advanced Opening Range Breakout (ORB) indicator that tracks price breakouts from the first 5, 15, 30, and 60 minutes of the trading session. It provides complete trade management including entry signals, stop-loss placement, take-profit targets, and position sizing calculations.

The ORB strategy is based on the concept that the opening range of a trading session often acts as support/resistance, and breakouts from this range tend to lead to significant moves.

snapshot



What Makes This Different?

Most ORB indicators simply draw horizontal lines and leave you to figure out the rest. This indicator goes several steps further:

Multi-Stage Tracking
Instead of just one ORB timeframe, this tracks FOUR simultaneously (5min, 15min, 30min, 60min). Each stage builds on the previous one, giving you multiple trading opportunities throughout the session.

Active Trade Management
When a breakout occurs, the indicator automatically calculates and displays entry price, stop-loss, and multiple take-profit targets. These lines extend forward and update in real-time until the trade completes.

Cycle Detection
Unlike indicators that only show the first breakout, this tracks the complete cycle: Breakout → Retest → Re-breakout. You can see when price returns to test the ORB level after breaking out (potential re-entry).

Failed Breakout Warning
If price breaks out but quickly returns inside the range (within a few bars), the label changes to "FAILED BREAK" - warning you to exit or avoid the trade.

Position Sizing Calculator
Built-in risk management that tells you exactly how many shares to buy based on your account size and risk tolerance. No more guessing or manual calculations.

Advanced Filtering
Optional filters for volume confirmation, trend alignment, and Fair Value Gaps (FVG) to reduce false signals and improve win rate.

snapshot



Core Features Explained

### 1. Multi-Stage ORB Levels

The indicator builds four separate Opening Range levels:

ORB 5 - First 5 minutes (fastest signals, most volatile)
ORB 15 - First 15 minutes (balanced, most popular)
ORB 30 - First 30 minutes (slower, more reliable)
ORB 60 - First 60 minutes (slowest, most confirmed)


Each level is drawn as a horizontal range on your chart. As time progresses, the ranges expand to include more price action. You can enable or disable any stage and assign custom colors to each.

How it works: During the opening minutes, the indicator tracks the highest high and lowest low. Once the time period completes, those levels become your ORB high and low for that stage.

### 2. Breakout Detection

When price closes outside the ORB range, a label appears:

BREAK UP (green label above price) - Price closed above ORB High
BREAK DOWN (red label below price) - Price closed below ORB Low


The label shows which ORB stage triggered (ORB5, ORB15, etc.) and the cycle number if tracking multiple breakouts.

Important: Signals appear on bar close only - no repainting. What you see is what you get.

### 3. Retest Detection

After price breaks out and moves away, if it returns to test the ORB level, a "RETEST" label appears (orange). This indicates:

The original breakout level is now acting as support/resistance
Potential re-entry opportunity if you missed the first breakout
Confirmation that the level is significant


The indicator requires price to move a minimum distance away before considering it a valid retest (configurable in settings).

### 4. Failed Breakout Detection

If price breaks out but returns inside the ORB range within a few bars (before the breakout is "committed"), the original label changes to "FAILED BREAK" in orange.

This warns you:
The breakout lacked conviction
Consider exiting if already in the trade
Wait for better setup


Committed Breakout: The indicator tracks how many bars price stays outside the range. Only after staying outside for the minimum number of bars does it become a committed breakout that can be retested.

snapshot


### 5. TP/SL Lines (Trade Management)

When a breakout occurs, colored horizontal lines appear showing:

Entry Line (cyan for long, orange for short) - Your entry price (the ORB level)
Stop Loss Line (red) - Where to exit if trade goes against you
TP1, TP2, TP3 Lines (same color as entry) - Profit targets at 1R, 2R, 3R


These lines extend forward as new bars form, making it easy to track your trade. When a target is hit, the line turns green and the label shows a checkmark.

Lines freeze (stop updating) when:
Stop loss is hit
The final enabled take-profit is hit
End of trading session (optional setting)


### 6. Position Sizing Dashboard

The dashboard (bottom-left corner by default) shows real-time information:

Current ORB stage and range size
Breakout status (Inside Range / Break Up / Break Down)
Volume confirmation (if filter enabled)
Trend alignment (if filter enabled)
Entry and Stop Loss prices
All enabled Take Profit levels with percentages
Risk/Reward ratio
Position sizing: Max shares to buy and total risk amount


Position Sizing Example:
If your account is $25,000 and you risk 1% per trade ($250), and the distance from entry to stop loss is $0.50, the calculator shows you can buy 500 shares (250 / 0.50 = 500).

snapshot


### 7. FVG Filter (Fair Value Gap)

Fair Value Gaps are price inefficiencies - gaps left by strong momentum where one candle's high doesn't overlap with a previous candle's low (or vice versa).

When enabled, this filter:
Detects bullish and bearish FVGs
Draws semi-transparent boxes around these gaps
Only allows breakout signals if there's an FVG near the breakout level


Why this helps: FVGs indicate institutional activity. Breakouts through FVGs tend to be stronger and more reliable.

Proximity setting: Controls how close the FVG must be to the ORB level. 2.0x means the breakout can be within 2 times the FVG size - a reasonable default.

### 8. Volume & Trend Filters

Volume Filter:
Requires current volume to be above average (customizable multiplier). High volume breakouts are more likely to sustain.

Set minimum multiplier (e.g., 1.5x = 50% above average)
Set "strong volume" multiplier (e.g., 2.5x) that bypasses other filters
Dashboard shows current volume ratio


Trend Filter:
Only shows breakouts aligned with a higher timeframe trend. Choose from:
VWAP - Price above/below volume-weighted average
EMA - Price above/below exponential moving average
SuperTrend - ATR-based trend indicator
Combined modes (VWAP+EMA, VWAP+SuperTrend) for stricter filtering


### 9. Pullback Filter (Advanced)

Purpose:
Waits for price to pull back slightly after initial breakout before confirming the signal.
This reduces false breakouts from immediate reversals.

How it works:
- After breakout is detected, indicator waits for a small pullback (default 2%)
- Once pullback occurs AND price breaks out again, signal is confirmed
- If no pullback within timeout period (5 bars), signal is issued anyway

Settings:
Enable Pullback Filter: Turn this filter on/off
Pullback %: How much price must pull back (2% is balanced)
Timeout (bars): Max bars to wait for pullback (5 is standard)


When to use:
- Choppy markets with many fake breakouts
- When you want higher quality signals
- Combine with Volume filter for maximum confirmation

Trade-off:
- Better signal quality
- May miss some valid fast moves
- Slight entry delay

snapshot


How to Use This Indicator

### For Beginners - Simple Setup

Add the indicator to your chart (5-minute or 15-minute timeframe recommended)
Leave all default settings - they work well for most stocks
Watch for BREAK UP or BREAK DOWN labels to appear
Check the dashboard for entry, stop loss, and targets
Use the position sizing to determine how many shares to buy


Basic Trading Plan:
Wait for a clear breakout label
Enter at the ORB level (or next candle open if you're late)
Place stop loss where the red line indicates
Take profit at TP1 (50% of position) and TP2 (remaining 50%)


### For Advanced Traders - Customized Setup

Choose which ORB stages to track (you might only want ORB15 and ORB30)
Enable filters: Volume (stocks) or Trend (trending markets)
Enable FVG filter for institutional confirmation
Set "Track Cycles" mode to catch retests and re-breakouts
Customize stop loss method (ATR for volatile stocks, ORB% for stable ones)
Adjust risk per trade and account size for accurate position sizing


Advanced Strategy Example:
Enable ORB15 only (disable others for cleaner chart)
Turn on Volume filter at 1.5x with Strong at 2.5x
Enable Trend filter using VWAP
Set Signal Mode to "Track Cycles" with Max 3 cycles
Wait for aligned breakouts (Volume + Trend + Direction)
Enter on retest if you missed the initial break


### Timeframe Recommendations

5-minute chart: Scalping, very active trading, crypto
15-minute chart: Day trading, balanced approach (most popular)
30-minute chart: Swing entries, less screen time
60-minute chart: Position trading, longer holds


The indicator works on any intraday timeframe, but ORB is fundamentally a day trading strategy. Daily charts don't make sense for ORB.

Pine Script®

DEFAULT CONFIGURATION 

ON by Default:
• All 4 ORB stages (5/15/30/60)
• Breakout Detection
• Retest Labels
• All TP levels (1/1.5/2/3)
• TP/SL Lines (Detailed mode)
• Dashboard (Bottom Left, Dark theme)
• Position Size Calculator

OFF by Default (Optional Filters):
• FVG Filter
• Pullback Filter
• Volume Filter
• Trend Filter
• HTF Bias Check
• Alerts

Recommended for Beginners:
• Leave all defaults
• Session Mode: Auto-Detect
• Signal Mode: Track Cycles
• Stop Method: ATR
• Add Volume Filter if trading stocks

 Recommended for Advanced: 
• Enable ORB15 + ORB30 only (disable 5 & 60)
• Enable: Volume + Trend + FVG 
• Signal Mode: Track Cycles, Max 3 
• Stop Method: ATR or Safer 
• Enable HTF Daily bias check

Expand 27 lines


## Settings Guide

The settings are organized into logical groups. Here's what each section controls:

### ORB COLORS Section

Show Edge Labels: Display "ORB 5", "ORB 15" labels at the right edge of the levels
Background: Fill the area between ORB high/low with color
Transparency: How see-through the background is (95% is nearly invisible)
Enable ORB 5/15/30/60: Turn each stage on or off individually
Colors: Assign colors to each ORB stage for easy identification


### SESSION SETTINGS Section

Session Mode: Choose trading session (Auto-Detect works for most instruments)
Custom Session Hours: Define your own hours if needed (format: HHMM-HHMM)


Auto-Detect uses the instrument's natural hours (stocks use exchange hours, crypto uses 24/7).

### BREAKOUT DETECTION Section

Enable Breakout Detection: Master switch for signals
Show Retest Labels: Display retest signals
Label Size: Visual size for all labels (Small recommended)
Enable FVG Filter: Require Fair Value Gap confirmation
Show FVG Boxes: Display the gap boxes on chart
Signal Mode: "First Only" = one signal per direction per day, "Track Cycles" = multiple signals
Max Cycles: How many breakout-retest cycles to track (6 is balanced)
Breakout Buffer: Extra distance required beyond ORB level (0.1-0.2% recommended)
Min Distance for Retest: How far price must move away before retest is valid (2% recommended)
Min Bars Outside ORB: Bars price must stay outside for committed breakout (2 is balanced)


### TARGETS & RISK Section

Enable Targets & Stop-Loss: Calculate and show trade management
TP1/TP2/TP3 checkboxes: Select which profit targets to display
Stop Method: How to calculate stop loss placement
- ATR: Based on volatility (best for most cases)
- ORB %: Fixed % of ORB range
- Swing: Recent swing high/low
- Safer: Widest of all methods
ATR Length & Multiplier: Controls ATR stop distance (14 period, 1.5x is standard)
ORB Stop %: Percentage beyond ORB for stop (20% is balanced)
Swing Bars: Lookback period for swing high/low (3 is recent)


### TP/SL LINES Section

Show TP/SL Lines: Display horizontal lines on chart
Label Format: "Short" = minimal text, "Detailed" = shows prices
Freeze Lines at EOD: Stop extending lines at session close


### DASHBOARD Section

Show Info Panel: Display the metrics dashboard
Theme: Dark or Light colors
Position: Where to place dashboard on chart
Toggle rows: Show/hide specific information rows
Calculate Position Size: Enable the position sizing calculator
Risk Mode: Risk fixed $ amount or % of account
Account Size: Your total trading capital
Risk %: Percentage to risk per trade (0.5-1% recommended)


### VOLUME FILTER Section

Enable Volume Filter: Require volume confirmation
MA Length: Average period (20 is standard)
Min Volume: Required multiplier (1.5x = 50% above average)
Strong Volume: Multiplier that bypasses other filters (2.5x)


### TREND FILTER Section

Enable Trend Filter: Require trend alignment
Trend Mode: Method to determine trend (VWAP is simple and effective)
Custom EMA Length: If using EMA mode (50 for swing, 20 for day trading)
SuperTrend settings: Period and Multiplier if using SuperTrend mode


### HIGHER TIMEFRAME Section

Check Daily Trend: Display higher timeframe bias in dashboard
Timeframe: What TF to check (D = daily, recommended)
Method: Price vs MA (stable) or Candle Direction (reactive)
MA Period: EMA length for Price vs MA method (20 is balanced)
Min Strength %: Minimum strength threshold for HTF bias to be considered
- For "Price vs MA": Minimum distance (%) from moving average
- For "Candle Direction": Minimum candle body size (%)
- 0.5% is balanced - increase for stricter filtering
- Lower values = more signals, higher values = only strong trends


### ALERTS Section

Enable Alerts: Master switch (must be ON to use any alerts)
Breakout Alerts: Notify on ORB breakouts
Retest Alerts: Notify when price retests after breakout
Failed Break Alerts: Notify on failed breakouts
Stage Complete Alerts: Notify when each ORB stage finishes forming


After enabling desired alert types, click "Create Alert" button, select this indicator, choose "Any alert() function call".

## Tips & Best Practices

### General Trading Tips

ORB works best on liquid instruments (stocks with good volume, major crypto pairs)
First hour of the session is most important - that's when ORB is forming
Breakouts WITH the trend have higher success rates - use the trend filter
Failed breakouts are common - use the "Min Bars Outside" setting to filter weak moves
Not every day produces good ORB setups - be patient and selective


### Position Sizing Best Practices

Never risk more than 1-2% of your account on a single trade
Use the built-in calculator - don't guess your position size
Update your account size monthly as it grows
Smaller accounts: use $ Amount mode for simplicity
Larger accounts: use % of Account mode for scaling


### Take Profit Strategy

Most traders use: 50% at TP1, 50% at TP2
Aggressive: Hold through TP1 for TP2 or TP3
Conservative: Full exit at TP1 (1:1 risk/reward)
After TP1 hits, consider moving stop to breakeven
TP3 rarely hits - only on strong trending days


### Filter Combinations

Maximum Quality: Volume + Trend + FVG (fewest signals, highest quality)
Balanced: Volume + Trend (good quality, reasonable frequency)
Active Trading: No filters or Volume only (many signals, lower quality)
Trending Markets: Trend filter essential (indices, crypto)
Range-Bound: Volume + FVG (avoid trend filter)


### Common Mistakes to Avoid

Chasing breakouts - wait for the bar to close, don't FOMO into wicks
Ignoring the stop loss - always use it, move it manually if needed
Over-leveraging - the calculator shows MAX shares, you can buy less
Trading every signal - quality > quantity, use filters
Not tracking results - keep a journal to see what works for YOU


## Pros and Cons

### Advantages

Complete all-in-one solution - from signal to position sizing
Multiple timeframes tracked simultaneously
Visual clarity - easy to see what's happening
Cycle tracking catches opportunities others miss
Built-in risk management eliminates guesswork
Customizable filters for different trading styles
No repainting - what you see is locked in
Works across multiple markets (stocks, forex, crypto)


### Limitations

Intraday strategy only - doesn't work on daily charts
Requires active monitoring during first 1-2 hours of session
Not suitable for after-hours or extended sessions by default
Can produce many signals in choppy markets (use filters)
Dashboard can be overwhelming for complete beginners
Performance depends on market conditions (trends vs ranges)
Requires understanding of risk management concepts


### Best For

Day traders who can watch the first 1-2 hours of market open
Traders who want systematic entry/exit rules
Those learning proper position sizing and risk management
Active traders comfortable with multiple signals per day
Anyone trading liquid instruments with clear sessions


### Not Ideal For

Swing traders holding multi-day positions
Set-and-forget / passive investors
Traders who can't watch market open
Complete beginners unfamiliar with trading concepts
Low volume / illiquid instruments


## Frequently Asked Questions

Q: Why are no signals appearing?
A: Check that you're on an intraday timeframe (5min, 15min, etc.) and that the current time is within your session hours. Also verify that "Enable Breakout Detection" is ON and at least one ORB stage is enabled. If using filters, they might be blocking signals - try disabling them temporarily.

Q: What's the best ORB stage to use?
A: ORB15 (15 minutes) is most popular and balanced. ORB5 gives faster signals but more noise. ORB30 and ORB60 are slower but more reliable. Many traders use ORB15 + ORB30 together.

Q: Should I enable all the filters?
A: Start with no filters to see all signals. If too many false signals, add Volume filter first (stocks) or Trend filter (trending markets). FVG filter is most restrictive - use for maximum quality but fewer signals.

Q: How do I know which stop loss method to use?
A: ATR works for most cases - it adapts to volatility. Use ORB% if you want predictable stop placement. Swing is for respecting chart structure. Safer gives you the most room but largest risk.

Q: Can I use this for swing trading?
A: Not really - ORB is fundamentally an intraday strategy. The ranges reset each day. For swing trading, look at weekly support/resistance or moving averages instead.

Q: Why do TP/SL lines disappear sometimes?
A: Lines freeze (stop extending) when: stop loss is hit, the last enabled take-profit is hit, or end of session arrives (if "Freeze at EOD" is enabled). This is intentional - the trade is complete.

Q: What's the difference between "First Only" and "Track Cycles"?
A: "First Only" shows one breakout UP and one DOWN per day maximum - clean but might miss opportunities. "Track Cycles" shows breakout-retest-rebreak sequences - more signals but busier chart.

Q: Is position sizing accurate for options/forex?
A: The calculator is designed for shares (stocks). For options, ignore the share count and use the risk amount. For forex, you'll need to adapt the lot size calculation manually.

Q: How much capital do I need to use this?
A: The indicator works for any account size, but practical day trading typically requires $25,000 in the US due to Pattern Day Trader rules. Adjust the "Account Size" setting to match your capital.

Q: Can I backtest this strategy?
A: This is an indicator, not a strategy script, so it doesn't have built-in backtesting. You can visually review historical signals or code a strategy script using similar logic.

Q: Why does the dashboard show different entry price than the breakout label?
A: If you're looking at an old breakout, the ORB levels may have changed when the next stage completed. The dashboard always shows the CURRENT active range and trade setup.

Q: What's a good win rate to expect?
A: ORB strategies typically see 40-60% win rate depending on market conditions and filters used. The strategy relies on positive risk/reward ratios (2:1 or better) to be profitable even with moderate win rates.

Q: Does this work on crypto?
A: Yes, but crypto trades 24/7 so you need to define what "session start" means. Use Session Mode = Custom and set your preferred daily reset time (e.g., 0000-2359 UTC).

## Credits & Transparency

### Development

This indicator was developed with the assistance of AI technology to implement complex ORB trading logic.

The strategy concept, feature specifications, and trading logic were designed by the publisher. The implementation leverages modern development tools to ensure:
Clean, efficient, and maintainable code
Comprehensive error handling and input validation
Detailed documentation and user guidance
Performance optimization


### Trading Concepts

This indicator implements several public domain trading concepts:

Opening Range Breakout (ORB): Trading strategy popularized by Toby Crabel, Mark Fisher and many more talanted traders.
Fair Value Gap (FVG): Price imbalance concept from ICT methodology
SuperTrend: ATR-based trend indicator using public formula
Risk/Reward Ratio: Standard risk management principle


All mathematical formulas and technical concepts used are in the public domain.

### Pine Script
Uses standard TradingView built-in functions:
Pine Script®

ta.ema(), ta.atr(), ta.vwap(), ta.highest(), ta.lowest(), request.security()


No external libraries or proprietary code from other authors.

## Disclaimer

This indicator is provided for educational and informational purposes only. It is not financial advice.

Trading involves substantial risk of loss and is not suitable for every investor. Past performance shown in examples is not indicative of future results.

The indicator provides signals and calculations, but trading decisions are solely your responsibility. Always:
Test strategies on paper before using real money
Never risk more than you can afford to lose
Understand that all trading involves risk
Consider seeking advice from a licensed financial advisor


The publisher makes no guarantees regarding accuracy, profitability, or performance. Use at your own risk.

---

Version: 3.0
Pine Script Version: v6
Last Updated: October 2024

For support, questions, or suggestions, please comment below or send a private message.

---

Happy trading, and remember: consistent risk management beats perfect entry timing every time.
Oct 29
Release Notes
Completely redesigned the architecture.

### Fixed:

**ORB STAGE INDEPENDENCE:**
- Separated all ORB stages (5/15/30/60 min) to function independently
- Each ORB stage now has its own detection logic for breakouts and retests
- Users can toggle individual stages on/off without affecting others

**DASHBOARD IMPROVEMENTS:**
- Enhanced table layout for clearer status visibility
- Better organization of active ORB information
- Improved readability of current market state
- More intuitive display of trade parameters and risk metrics

snapshot
Oct 29
Release Notes
Fix #1: Dashboard Session Detection
**Problem:** Dashboard showed active ORB during pre-market/after-hours instead of "NOT IN SESSION".
**Solution:** Now uses `session.ismarket` for stocks to accurately detect Regular Trading Hours (RTH).

Fix #2: Entry Price Calculation
**Problem:** Entry price was set to ORB boundary (High/Low) instead of actual breakout bar close, making all SL/TP calculations unrealistic.
**Solution:** Changed `entry = activeHigh/activeLow` to `entry = close` for both UP and DOWN breakouts.
Oct 29
Release Notes
Small updates
Oct 30
Release Notes
1. Alert System Simplification
Converted all alert toggles (enableAlerts, alertBreakouts, etc.) from user inputs to hardcoded `true` constants, removing clutter from settings while keeping all alert types available in TradingView's Alert UI.

2. 24/7 Market Daily Reset
Replaced time-gap detection with calendar day change logic (`dayofmonth != dayofmonth[1]`) for crypto/futures, ensuring ORB resets daily at midnight regardless of continuous trading.

3. HTF Dashboard Intelligence
Added bar end-time calculation (`time + timeframe.in_seconds() * 1000`) to dashboard display, showing "Complete (This Bar)" when current bar timespan covers the ORB period, providing accurate status on higher timeframes without changing internal logic.
6 days ago
Release Notes
Big updates:

Session Statistics & Performance Tracking:
The indicator now automatically tracks your trading performance throughout each session
You can see how many trades won versus lost without manually counting them
The system calculates your total Risk to Reward performance for the entire session automatically
It remembers your best winning trade and worst losing trade of the day
Your win rate percentage is calculated in real time so you always know your success rate
A new statistics row appears at the bottom of the dashboard showing all performance metrics
The statistics display uses color coding to show if you are profitable or losing for the session
Detailed tooltips show your average winning size and average losing size when you hover over stats


Session Status & User Experience:
When markets are closed the dashboard now shows a clear message explaining why there is no data
The not in session message tells you the exact time window when the indicator will start working again
Session status display is smarter and only shows statistics when you actually have trades for the day
The dashboard header changes color and adds arrows when you have an active breakout trade
All performance data resets automatically when a new trading session begins


If you like and use my work, a kind word and a boost will be appreciated ;-)
5 days ago
Release Notes
HTF Gap Fix - One-Sentence Explanation

Fixed white gaps in higher timeframes by checking if a candle's entire time range (from its open to the next candle's open) overlaps with the ORB period, instead of only checking the candle's opening time, because a candle represents a time range, not a single point in time.**
5 days ago
Release Notes

Fixed dashboard
Fixed display logic to correctly detect Replay mode vs Live mode, including proper weekend handling. Dashboard now hides correctly on weekends/market closed and displays properly during Replay sessions.

Added Types
Fixed ETFs and indices to use NYSE trading hours instead of 24/7 mode by adding 'fund' and 'index' types to all stock-like symbol checks, which resolves late breakout detection on symbols like SPY, QQQ, and VIX.

Enhanced The Stop-Loss System with 7 Methods
The indicator now offers 7 professional stop-loss calculation methods:
ATR - Volatility-based with automatic price boost for high-priced assets (1.5×-2.0× for assets over $1000).
ORB % - Fixed 20% of ORB range beyond breakout level.
Swing - Places stop at recent swing high/low for technical structure.
Safer - Uses the widest stop from ATR×2.5, ORB×50%, or Swing.
Scaled ATR - Auto-adjusts multiplier from 1.5× to 3.0× based on asset price.
% Based - Simple fixed percentage from entry (default 1.0%).
Smart Adaptive - Combines ATR, ORB, and price analysis for optimal placement.\
All methods include minimum distance protection that scales with price (0.3%-1.0%) to prevent unrealistic stops on expensive assets while maintaining each method's unique logic.
3 days ago
Release Notes

Huge shoutout to the incredible community of traders using my indicators that's developed here so fast! Your dedication to using the indicator and constantly helping improve and fix the code means the world to me - thank you!

What I did in the last update:
Fixed critical bug where breakout detection logic was using incorrect ORB levels after a larger ORB stage completed. When a breakout occurred on ORB5 and then ORB15 completed, the retest detection and failed break logic would incorrectly use the new ORB15 levels instead of the original ORB5 levels where the breakout happened. This caused false failed break signals and incorrect retest detection. Solution adds tradeOrbHigh and tradeOrbLow variables that store the ORB levels at breakout moment and remain fixed throughout the trade lifecycle. Also fixed trend filter bug where SHORT breakouts were incorrectly checking for uptrend instead of downtrend, and fixed barsOutside counter not resetting when price returned inside the range.
Fixed the base ATR calculation for SHORT positions to more accurately represent the actual calculation state.

2 days ago
Release Notes
Last fixes
Fixed dashboard for pre-market/after-hours and added a simple closed-hours status.
Header now labels data as “Today” or “Yesterday” and uses “Last” instead of “Active” when showing past-session data.
Fixed date-format bug so no runtime errors.
Dashboard correctly supports Replay mode and shows “[REPLAY]” in tooltips.
Added automatic currency-rate updates and stronger support for crypto and options.
Updated ADR/ATR calculation.


Thanks everyone

Crazy more indicators on the way.

Are you using my BIAS TABLE indicator?
2 days ago
Release Notes
Removed un-needed descriptions from the code
4 hours ago
Release Notes
Fixes and thoughs:

Fixed Forien market session (Like London) time not presenting correctly
with great help from Crucialblockchain (Thanks buddy) from our new little community

And a little helper from me:

This indicator was designed for stocks and grew into a wonderful beast thanks to the community.
I’ve prepared a short guide for anyone trading non-equities.

Forex (FX)
Session anchor: London 08:00 and early New York 08:00–09:30 (skip dead Asian hours).
ORB window: 5m (fast) or 15m (clean).
Entry: Stop-on-break (intrabar); keep buffer tiny (0–0.1×ATR or 2–5 pips).
Filters: Volume Off (tick-volume), Trend soft (EMA20/50 alignment).
Guards & SL: Max distance from box edge 20–30%; SL = ATR×1.0–1.5 or mid-box if range is huge.
Tip: Prefer 3–5m execution; review bias on 15m/1h.


Crypto
Market is 24/7. Use 00:00 UTC (daily open) or high-liquidity windows (Asia 00:00–03:00 UTC; US 13:00–17:00 UTC).
ORB window: 15m/30m (weekends: 30m/60m to cut noise).
Entry: Stop-on-break with fixed % buffer 0.05–0.10% to dodge wicks.
Filters: Volume filter On only on venues with reliable volume; better use RVOL (relative volume).
SL/Guards: ATR×1.2–1.8; block signals if ORB range is tiny; avoid illiquid micro-caps.
Tip: 5–15m charts; HTF bias on 4h/1d.


Indices & Index Futures (e.g., US500, NAS100)
Session anchor: RTH 09:30 ET (premarket can be noisy).
ORB window: 5m (momentum) or 15m (stable).
Entry: Close-confirm On or stop-on-break with 0.05–0.10% buffer.
Filters: Volume/RVOL On (futures have real volume); keep trend filter moderate.
SL/Targets: Opposite box or ATR×1.0–1.5; partials at 1R/2R/3R; trail after ≥1R.
Tip: Check 1h/4h bias; beware news spikes.


Gold & Oil (XAUUSD/WTI and their futures)
Session anchor: London + New York overlaps; avoid thin Asia for spot/CFD.
ORB window: 15m (30m on high-vol days).
Entry: Stop-on-break; small % buffer.
Filters: For spot/CFD → Volume Off; for futures → RVOL On.
SL: ATR×1.5–2.0 (these instruments whip); max-distance guard 25–35%.


General safeguards (all non-equities)
Add “Max distance from edge” to prevent late entries.
If spread is large or range is tiny, skip the trade or move to a more liquid symbol (e.g., EURUSD/GBPUSD/USDCAD for FX).
Use intrabar stop orders when you want earlier fills; use close-confirm when you want cleaner signals.