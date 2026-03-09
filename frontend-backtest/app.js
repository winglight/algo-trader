let apiBaseInput = null;
let pingBtn = null;
let pingResult = null;
let runForm = null;
let runResult = null;
let runsList = null;
let refreshRunsBtn = null;
let compareBtn = null;
let strategySelect = null;
let symbolsInput = null;
let timeframeInput = null;
let startTimeInput = null;
let endTimeInput = null;
let exitProfileSelect = null;
let exitParams = null;
let reportShell = null;
let reportEmpty = null;
let reportView = null;
let reportKicker = null;
let reportTitle = null;
let reportMeta = null;
let reportStatus = null;
let reportGeneratedAt = null;
let summaryMetrics = null;
let equityChart = null;
let equityLegend = null;
let reportOverview = null;
let orderStats = null;
let riskStats = null;
let eventsCount = null;
let eventsTimeline = null;
let toggleTradesBtn = null;
let tradesSection = null;
let tradesCount = null;
let tradesTableBody = null;
let logsTimeline = null;

let compareShell = null;
let compareEmpty = null;
let compareView = null;
let compareHeadline = null;
let compareBars = null;
let compareTableBody = null;

const API_BASE_STORAGE_KEY = "backtest_console_api_base";
const checkedRuns = new Set();
const strategyIndex = new Map();
const strategyDetailCache = new Map();
const runCache = new Map();
let currentTrades = [];
let exitProfiles = [];
let activeRunId = null;

const backtestCapabilities = {
  strategies: true,
  exitProfiles: true,
};

function apiBase() {
  const value = apiBaseInput.value.trim().replace(/\/+$/, "");
  localStorage.setItem(API_BASE_STORAGE_KEY, value);
  return value;
}

async function request(path, options = {}) {
  const response = await fetch(`${apiBase()}${path}`, options);
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${detail}`);
  }
  return response.json();
}

function toIso(value) {
  if (!value) {
    return null;
  }
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) {
    return null;
  }
  return date.toISOString();
}

function toRangeStartIso(value) {
  if (!value) {
    return null;
  }
  return toIso(`${value}T00:00`);
}

function toRangeEndIso(value) {
  if (!value) {
    return null;
  }
  return toIso(`${value}T00:00`);
}

function formatDate(value) {
  if (!value) {
    return "n/a";
  }
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) {
    return String(value);
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function formatDateTime(value) {
  if (!value) {
    return "n/a";
  }
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) {
    return String(value);
  }
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date);
}

function formatNumber(value, digits = 2) {
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "n/a";
  }
  return new Intl.NumberFormat("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(number);
}

function formatInteger(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "n/a";
  }
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(number);
}

function formatPercent(value, digits = 2) {
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "n/a";
  }
  return `${formatNumber(number * 100, digits)}%`;
}

function formatMoney(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "n/a";
  }
  return `$${formatNumber(number, 2)}`;
}

function formatDurationSeconds(value) {
  const totalSeconds = Number(value);
  if (!Number.isFinite(totalSeconds)) {
    return "n/a";
  }
  const seconds = Math.max(0, Math.round(totalSeconds));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remain = seconds % 60;
  if (hours > 0) {
    return `${hours}h ${minutes}m`;
  }
  if (minutes > 0) {
    return `${minutes}m ${remain}s`;
  }
  return `${remain}s`;
}

function isPositive(value) {
  return Number(value) > 0;
}

function isNegative(value) {
  return Number(value) < 0;
}

function textClassForValue(value) {
  if (isPositive(value)) {
    return "text-positive";
  }
  if (isNegative(value)) {
    return "text-negative";
  }
  return "";
}

function statusClass(status) {
  const token = String(status || "").toLowerCase();
  if (!token) {
    return "";
  }
  if (token.includes("run")) {
    return "status-running";
  }
  if (token.includes("fail") || token.includes("error")) {
    return "status-failed";
  }
  return `status-${token}`;
}

function setStatusCard(target, message, tone = "muted") {
  target.className = "status-card";
  if (tone === "muted") {
    target.classList.add("status-card-muted");
  } else if (tone === "error") {
    target.classList.add("status-card-error");
  }
  target.textContent = message;
}

function setHtml(target, html) {
  target.innerHTML = html;
}

function resolveParameterValue(parameters, definitions, keys) {
  for (const key of keys) {
    if (parameters && parameters[key] != null) {
      return parameters[key];
    }
  }
  for (const key of keys) {
    const def = definitions.find((entry) => entry && entry.name === key);
    if (def && def.value != null) {
      return def.value;
    }
    if (def && def.defaultValue != null) {
      return def.defaultValue;
    }
  }
  return null;
}

function parseSymbolList(value) {
  if (Array.isArray(value)) {
    return value.map((item) => String(item).trim()).filter(Boolean);
  }
  if (typeof value === "string") {
    return value
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return [];
}

function resolveSymbols(parameters, definitions, strategy) {
  const result = [];
  const candidates = parseSymbolList(resolveParameterValue(parameters, definitions, ["symbols"]));
  for (const item of candidates) {
    if (!result.includes(item)) {
      result.push(item);
    }
  }
  const primary =
    resolveParameterValue(parameters, definitions, ["symbol", "primary_symbol"]) ||
    strategy.primary_symbol;
  const secondary =
    resolveParameterValue(parameters, definitions, ["symbol2", "secondary_symbol"]) ||
    strategy.secondary_symbol;
  for (const item of [primary, secondary]) {
    if (typeof item === "string" && item.trim()) {
      const token = item.trim().toUpperCase();
      if (!result.includes(token)) {
        result.push(token);
      }
    }
  }
  return result;
}

function resolveTimeframe(parameters, definitions) {
  const intervals = resolveParameterValue(parameters, definitions, ["intervals"]);
  if (Array.isArray(intervals) && intervals.length > 0) {
    return String(intervals[0]).trim();
  }
  return resolveParameterValue(parameters, definitions, [
    "interval",
    "entry_timeframe",
    "timeframe",
    "bar_timeframe",
  ]);
}

function renderExitParams(profileId) {
  exitParams.innerHTML = "";
  const profile = exitProfiles.find((item) => item.id === profileId);
  if (!profile) {
    return;
  }
  profile.parameters.forEach((param) => {
    const wrapper = document.createElement("label");
    wrapper.className = "field";
    wrapper.innerHTML = `
      <span>${param.label}</span>
      <input
        data-param="${param.name}"
        data-type="${param.type}"
        type="${param.type === "number" ? "number" : "text"}"
        step="${param.step ?? "any"}"
        min="${param.min ?? ""}"
        max="${param.max ?? ""}"
        value="${param.default_value ?? ""}"
      />
    `;
    exitParams.appendChild(wrapper);
  });
}

function readExitParams() {
  const params = {};
  exitParams.querySelectorAll("input[data-param]").forEach((input) => {
    const name = input.dataset.param;
    const raw = input.value.trim();
    if (!name || !raw) {
      return;
    }
    if (input.dataset.type === "number") {
      const value = Number(raw);
      if (!Number.isNaN(value)) {
        params[name] = value;
      }
      return;
    }
    params[name] = raw;
  });
  return params;
}

function fallbackStrategies() {
  return [
    { name: "Mean Reversion", strategy_type: "mean_reversion", parameters: { symbol: "MNQ", interval: "5m" } },
    { name: "ORB FVG", strategy_type: "orb_fvg", parameters: { symbol: "MNQ", interval: "1m" } },
    { name: "BRR", strategy_type: "brr", parameters: { symbol: "MNQ", entry_timeframe: "5m" } },
    { name: "Momentum", strategy_type: "momentum", parameters: { symbol: "MNQ", interval: "5m" } },
    { name: "Dynamic ORB", strategy_type: "dynamic_orb_breakout", parameters: { symbol: "MNQ", interval: "5m" } },
    { name: "Buy The Dip", strategy_type: "buy_the_dip", parameters: { symbol: "MNQ", timeframe: "1h" } },
  ];
}

function fallbackExitProfiles() {
  return [
    {
      id: "fixed",
      name: "固定 RR",
      parameters: [
        { name: "rr_ratio", label: "RR Ratio", type: "number", default_value: 2 },
        { name: "risk_amount", label: "Risk Amount", type: "number", default_value: 100 },
      ],
    },
    {
      id: "atr",
      name: "ATR",
      parameters: [
        { name: "atr_period", label: "ATR Period", type: "number", default_value: 14 },
        { name: "atr_mult", label: "ATR Multiplier", type: "number", default_value: 2 },
      ],
    },
    {
      id: "trail_atr",
      name: "追踪 ATR",
      parameters: [
        { name: "atr_period", label: "ATR Period", type: "number", default_value: 14 },
        { name: "atr_mult", label: "ATR Multiplier", type: "number", default_value: 2 },
      ],
    },
  ];
}

function populateStrategies(items) {
  strategySelect.innerHTML = "";
  strategyIndex.clear();
  if (!items.length) {
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "未找到策略";
    strategySelect.appendChild(empty);
    return;
  }
  items.forEach((item, index) => {
    const value = item.id != null ? String(item.id) : item.strategy_type || item.name || `strategy-${index}`;
    strategyIndex.set(value, item);
    const option = document.createElement("option");
    option.value = value;
    option.textContent = item.name || item.strategy_type || value;
    strategySelect.appendChild(option);
  });
  strategySelect.value = strategySelect.options[0]?.value || "";
}

async function loadStrategies() {
  if (!backtestCapabilities.strategies) {
    populateStrategies(fallbackStrategies());
    await applyStrategyDefaults();
    return;
  }
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "加载中...";
  strategySelect.innerHTML = "";
  strategySelect.appendChild(placeholder);
  try {
    const payload = await request("/backtest/strategies");
    const items = Array.isArray(payload.items) ? payload.items : [];
    populateStrategies(items.length ? items : fallbackStrategies());
  } catch (_error) {
    populateStrategies(fallbackStrategies());
  }
  await applyStrategyDefaults();
}

async function loadExitProfiles() {
  if (backtestCapabilities.exitProfiles) {
    try {
      const payload = await request("/backtest/exit-profiles");
      exitProfiles = Array.isArray(payload.items) ? payload.items : [];
    } catch (_error) {
      exitProfiles = fallbackExitProfiles();
    }
  } else {
    exitProfiles = fallbackExitProfiles();
  }
  exitProfileSelect.innerHTML = "";
  exitProfiles.forEach((profile) => {
    const option = document.createElement("option");
    option.value = profile.id;
    option.textContent = profile.name;
    exitProfileSelect.appendChild(option);
  });
  exitProfileSelect.value = exitProfiles[0]?.id || "";
  renderExitParams(exitProfileSelect.value);
}

async function applyStrategyDefaults() {
  const selectedValue = strategySelect.value;
  const strategy = strategyIndex.get(selectedValue);
  if (!strategy) {
    return;
  }
  let detail = null;
  if (strategy.id != null) {
    if (strategyDetailCache.has(strategy.id)) {
      detail = strategyDetailCache.get(strategy.id);
    } else {
      try {
        detail = await request(`/backtest/strategies/${strategy.id}`);
        strategyDetailCache.set(strategy.id, detail);
      } catch (_error) {
        detail = null;
      }
    }
  }
  const parameters = detail?.strategy?.parameters || strategy.parameters || {};
  const definitions = Array.isArray(detail?.parameter_definitions) ? detail.parameter_definitions : [];
  const symbols = resolveSymbols(parameters, definitions, strategy);
  if (symbols.length) {
    symbolsInput.value = symbols.join(",");
  }
  const timeframe = resolveTimeframe(parameters, definitions);
  if (typeof timeframe === "string" && timeframe.trim()) {
    timeframeInput.value = timeframe.trim();
  }
}

function setDefaultDates() {
  const now = new Date();
  const end = new Date(now);
  const start = new Date(now);
  start.setDate(start.getDate() - 30);
  const format = (value) => {
    const local = new Date(value.getTime() - value.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 10);
  };
  if (!startTimeInput.value) {
    startTimeInput.value = format(start);
  }
  if (!endTimeInput.value) {
    endTimeInput.value = format(end);
  }
}

async function detectBacktestCapabilities() {
  try {
    const response = await fetch(`${apiBase()}/openapi.json`, { cache: "no-store" });
    if (!response.ok) {
      backtestCapabilities.strategies = false;
      backtestCapabilities.exitProfiles = false;
      return;
    }
    const payload = await response.json();
    const paths = payload && payload.paths ? payload.paths : {};
    backtestCapabilities.strategies = Boolean(paths["/backtest/strategies"]);
    backtestCapabilities.exitProfiles = Boolean(paths["/backtest/exit-profiles"]);
  } catch (_error) {
    backtestCapabilities.strategies = false;
    backtestCapabilities.exitProfiles = false;
  }
}

function renderRunList(items) {
  runsList.innerHTML = "";
  if (!items.length) {
    runsList.innerHTML = `<li class="empty-state empty-state-compact"><h3>暂无运行记录</h3><p>启动一次回测后，这里会出现报告入口和对比选项。</p></li>`;
    return;
  }
  items.forEach((run) => {
    const li = document.createElement("li");
    li.className = `run-item${run.run_id === activeRunId ? " is-active" : ""}`;
    const symbols = Array.isArray(run.symbols) && run.symbols.length ? run.symbols.join(", ") : "n/a";
    const checked = checkedRuns.has(run.run_id) ? "checked" : "";
    li.innerHTML = `
      <div class="run-item-head">
        <input type="checkbox" data-check="${run.run_id}" ${checked} />
        <div>
          <div class="run-item-title mono">${run.run_id}</div>
          <div class="run-item-subtitle">${run.strategy_name || "strategy"}</div>
        </div>
      </div>
      <div class="run-item-meta">
        <span class="meta-pill">${symbols}</span>
        <span class="meta-pill">${run.timeframe || "n/a"}</span>
        <span class="status-chip ${statusClass(run.status)}">${run.status || "unknown"}</span>
      </div>
      <div class="run-item-subtitle">运行区间: ${formatDateTime(run.start_time)} - ${formatDateTime(run.end_time)}</div>
      <div class="run-item-actions">
        <button data-report="${run.run_id}" type="button">查看报告</button>
        <button data-events="${run.run_id}" type="button" class="button-secondary">只看事件</button>
      </div>
    `;
    runsList.appendChild(li);
  });
}

async function refreshRuns(preferredRunId = activeRunId) {
  try {
    const payload = await request("/backtest/runs");
    const items = Array.isArray(payload.items) ? payload.items : [];
    items.forEach((run) => runCache.set(run.run_id, run));
    if (preferredRunId && !items.some((item) => item.run_id === preferredRunId)) {
      activeRunId = null;
    }
    renderRunList(items);
    if (!activeRunId && items.length > 0) {
      await showReport(items[0].run_id);
      return;
    }
    if (activeRunId) {
      renderRunList(items);
    }
  } catch (error) {
    setStatusCard(runResult, String(error), "error");
  }
}

function renderOverview(run, report) {
  const definitions = [
    ["Run ID", report.run_id],
    ["策略", report.strategy_name],
    ["Symbols", Array.isArray(report.symbols) ? report.symbols.join(", ") : "n/a"],
    ["Timeframe", report.timeframe],
    ["开始日期 (>=)", formatDateTime(run?.start_time)],
    ["结束日期 (<)", formatDateTime(run?.end_time)],
    ["创建时间", formatDateTime(run?.created_at)],
    ["完成时间", formatDateTime(run?.finished_at || run?.updated_at)],
  ];
  reportOverview.innerHTML = definitions
    .map(
      ([label, value]) => `
        <div>
          <dt>${label}</dt>
          <dd class="${label === "Run ID" ? "mono" : ""}">${value ?? "n/a"}</dd>
        </div>
      `
    )
    .join("");
}

function metricCard(label, value, note = "", tone = "") {
  return `
    <article class="metric-card">
      <div class="metric-label">${label}</div>
      <div class="metric-value ${tone}">${value}</div>
      <div class="metric-note">${note}</div>
    </article>
  `;
}

function renderSummaryMetrics(report) {
  const summary = report.summary || {};
  const order = report.order_stats || {};
  const risk = report.risk_stats || {};
  const conversion = report.conversion_stats || {};
  summaryMetrics.innerHTML = [
    metricCard("初始资金", formatMoney(summary.initial_cash), "回测初始权益"),
    metricCard("结束权益", formatMoney(summary.ending_equity), "回测结束权益"),
    metricCard("总收益率", formatPercent(summary.return_ratio), "return_ratio", textClassForValue(summary.return_ratio)),
    metricCard("最大回撤", formatPercent(summary.max_drawdown), "max_drawdown", "metric-negative"),
    metricCard("胜率", formatPercent(order.win_rate), `胜 ${formatInteger(order.wins)} / 负 ${formatInteger(order.losses)}`),
    metricCard("订单数", formatInteger(order.total_orders), `信号 ${formatInteger(order.total_signals)}`),
    metricCard("风控阻断", formatInteger(risk.blocked_by_risk), "blocked_by_risk"),
    metricCard("信号转化率", formatPercent(conversion.signal_to_order_conversion), "signal_to_order_conversion"),
  ].join("");
}

function renderStatList(target, rows) {
  target.innerHTML = rows
    .map(
      ([label, value, cssClass = ""]) => `
        <div class="stat-row">
          <span class="stat-name">${label}</span>
          <span class="stat-value ${cssClass}">${value}</span>
        </div>
      `
    )
    .join("");
}

function buildPolyline(points, width, height, minValue, maxValue, padding) {
  const range = maxValue - minValue || 1;
  return points
    .map((value, index) => {
      const x = padding + (index / Math.max(points.length - 1, 1)) * (width - padding * 2);
      const normalized = (value - minValue) / range;
      const y = height - padding - normalized * (height - padding * 2);
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
}

function renderEquityChart(curve) {
  if (!Array.isArray(curve) || !curve.length) {
    equityChart.innerHTML = `<div class="empty-state empty-state-compact"><h3>暂无权益曲线</h3><p>当前报告没有 ` + "`pnl_curve`" + ` 数据。</p></div>`;
    equityLegend.innerHTML = "";
    return;
  }

  const width = 900;
  const height = 300;
  const padding = 30;
  const equityValues = curve.map((item) => Number(item.equity) || 0);
  const drawdownValues = curve.map((item) => -Math.abs(Number(item.drawdown) || 0));
  const pnlValues = curve.map((item) => Number(item.pnl) || 0);
  const allValues = [...equityValues, ...drawdownValues];
  const minValue = Math.min(...allValues);
  const maxValue = Math.max(...allValues);
  const equityPolyline = buildPolyline(equityValues, width, height, minValue, maxValue, padding);
  const drawdownPolyline = buildPolyline(drawdownValues, width, height, minValue, maxValue, padding);
  const zeroY = (() => {
    const range = maxValue - minValue || 1;
    const normalized = (0 - minValue) / range;
    return height - padding - normalized * (height - padding * 2);
  })();
  const xForIndex = (index) =>
    padding + (index / Math.max(curve.length - 1, 1)) * (width - padding * 2);
  const yForValue = (value) => {
    const range = maxValue - minValue || 1;
    const normalized = (value - minValue) / range;
    return height - padding - normalized * (height - padding * 2);
  };
  const labelIndexes = Array.from(
    new Set([0, Math.floor((curve.length - 1) / 2), curve.length - 1].filter((index) => index >= 0))
  );
  const axisLabels = labelIndexes
    .map((index) => {
      const item = curve[index];
      return `<text x="${xForIndex(index).toFixed(2)}" y="${height - 6}" text-anchor="middle" class="chart-axis-label">${formatDate(item.timestamp || item.date)}</text>`;
    })
    .join("");
  const pointCircles = curve
    .map((item, index) => {
      const x = xForIndex(index);
      return `
        <circle cx="${x.toFixed(2)}" cy="${yForValue(equityValues[index]).toFixed(2)}" r="3.5" fill="#1569d6"></circle>
        <circle cx="${x.toFixed(2)}" cy="${yForValue(drawdownValues[index]).toFixed(2)}" r="3" fill="#c2410c"></circle>
      `;
    })
    .join("");
  const pointLabels = curve
    .filter((_, index) => labelIndexes.includes(index))
    .map((item, index) => {
      const originalIndex = labelIndexes[index];
      const x = xForIndex(originalIndex);
      const y = yForValue(drawdownValues[originalIndex]);
      return `<text x="${x.toFixed(2)}" y="${Math.min(height - 34, y - 8).toFixed(2)}" text-anchor="middle" class="chart-point-label">PnL ${formatMoney(pnlValues[originalIndex])} / DD ${formatMoney(Math.abs(drawdownValues[originalIndex]))}</text>`;
    })
    .join("");

  equityChart.innerHTML = `
    <svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="none" class="chart-svg" aria-label="equity curve chart">
      <rect x="0" y="0" width="${width}" height="${height}" fill="transparent"></rect>
      <line x1="${padding}" y1="${zeroY.toFixed(2)}" x2="${width - padding}" y2="${zeroY.toFixed(2)}" stroke="#c8d4e6" stroke-dasharray="6 6"></line>
      <polyline fill="none" stroke="#1569d6" stroke-width="4" stroke-linecap="round" stroke-linejoin="round" points="${equityPolyline}"></polyline>
      <polyline fill="none" stroke="#c2410c" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" points="${drawdownPolyline}"></polyline>
      ${pointCircles}
      ${pointLabels}
      ${axisLabels}
    </svg>
  `;

  const lastEquity = equityValues[equityValues.length - 1];
  const worstDrawdown = Math.min(...drawdownValues);
  equityLegend.innerHTML = `
    <span class="chart-legend-item"><span class="chart-swatch" style="background:#1569d6"></span>权益终值 ${formatMoney(lastEquity)}</span>
    <span class="chart-legend-item"><span class="chart-swatch" style="background:#c2410c"></span>最大曲线回撤 ${formatMoney(Math.abs(worstDrawdown))}</span>
    <span class="chart-legend-item">样本点 ${formatInteger(curve.length)}</span>
  `;
}

function renderEvents(events) {
  eventsCount.textContent = `${formatInteger(events.length)} 条事件`;
  if (!events.length) {
    eventsTimeline.innerHTML = `<div class="empty-state empty-state-compact"><h3>暂无事件</h3><p>当前运行没有返回事件列表。</p></div>`;
    return;
  }
  eventsTimeline.innerHTML = events
    .map((event) => {
      const payloadPairs = event.payload && Object.keys(event.payload).length
        ? Object.entries(event.payload)
            .map(([key, value]) => `<span>${key}: ${Array.isArray(value) ? value.join(", ") : value}</span>`)
            .join("")
        : "<span>无附加数据</span>";
      return `
        <div class="timeline-item">
          <div class="timeline-time">${formatDateTime(event.timestamp)}</div>
          <div class="timeline-card">
            <div class="timeline-title">
              <strong>${event.message || event.event_name}</strong>
              <span class="timeline-badge">${event.stage || "stage"}</span>
              <span class="timeline-badge">${event.level || "info"}</span>
            </div>
            <div class="run-item-subtitle mono">${event.event_name}</div>
            <div class="timeline-meta">${payloadPairs}</div>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderTrades(trades) {
  currentTrades = Array.isArray(trades) ? trades : [];
  tradesCount.textContent = `${formatInteger(currentTrades.length)} 笔已配对成交`;
  if (!currentTrades.length) {
    tradesTableBody.innerHTML = `<tr><td colspan="10">暂无成交订单</td></tr>`;
    return;
  }
  tradesTableBody.innerHTML = currentTrades
    .map(
      (trade, index) => `
        <tr>
          <td>${index + 1}</td>
          <td>${trade.side}</td>
          <td>${formatNumber(trade.quantity, 2)}</td>
          <td>${formatDateTime(trade.entry_time)}</td>
          <td>${formatNumber(trade.entry_price, 4)}</td>
          <td>${formatDateTime(trade.exit_time)}</td>
          <td>${formatNumber(trade.exit_price, 4)}</td>
          <td>${formatDurationSeconds(trade.holding_seconds)}</td>
          <td class="${textClassForValue(trade.pnl)}">${formatMoney(trade.pnl)}</td>
          <td>${trade.exit_reason || "n/a"}</td>
        </tr>
      `
    )
    .join("");
}

function renderLogs(logs) {
  if (!Array.isArray(logs) || !logs.length) {
    logsTimeline.innerHTML = `<div class="empty-state empty-state-compact"><h3>暂无日志</h3><p>当前 run 没有可展示的最近 7 天日志。</p></div>`;
    return;
  }
  logsTimeline.innerHTML = logs
    .map(
      (entry) => `
        <div class="timeline-item">
          <div class="timeline-time">${formatDateTime(entry.timestamp)}</div>
          <div class="timeline-card">
            <div class="timeline-title">
              <strong>${entry.message}</strong>
              <span class="timeline-badge">${entry.level || "info"}</span>
            </div>
            <div class="timeline-meta">
              ${Object.entries(entry.context || {})
                .map(([key, value]) => `<span>${key}: ${Array.isArray(value) ? value.join(", ") : value}</span>`)
                .join("")}
            </div>
          </div>
        </div>
      `
    )
    .join("");
}

function renderReport(run, report, events, trades, logs) {
  reportShell.classList.remove("is-empty");
  reportEmpty.hidden = true;
  reportView.hidden = false;
  reportKicker.textContent = "Backtest Report";
  reportTitle.textContent = `${report.strategy_name || "strategy"} · ${(report.symbols || []).join(", ") || "n/a"}`;
  reportMeta.textContent = `Timeframe ${report.timeframe || "n/a"} · Run ${report.run_id}`;
  reportStatus.textContent = report.status || "unknown";
  reportStatus.className = `status-chip ${statusClass(report.status)}`;
  reportGeneratedAt.textContent = `生成时间 ${formatDateTime(report.generated_at)}`;
  toggleTradesBtn.textContent = "Trade List";
  tradesSection.hidden = true;

  renderSummaryMetrics(report);
  renderOverview(run, report);
  renderEquityChart(report.pnl_curve || []);

  const order = report.order_stats || {};
  renderStatList(orderStats, [
    ["总信号数", formatInteger(order.total_signals)],
    ["总订单数", formatInteger(order.total_orders)],
    ["已成交订单", formatInteger(order.filled_orders)],
    ["胜单", formatInteger(order.wins)],
    ["负单", formatInteger(order.losses)],
    ["胜率", formatPercent(order.win_rate), textClassForValue(order.win_rate - 0.5)],
  ]);

  const risk = report.risk_stats || {};
  const conversion = report.conversion_stats || {};
  renderStatList(riskStats, [
    ["风险阻断次数", formatInteger(risk.blocked_by_risk)],
    ["平均持仓时长", formatDurationSeconds(risk.avg_holding_seconds)],
    ["信号到订单转化率", formatPercent(conversion.signal_to_order_conversion)],
    ["收益/回撤比", Number(report.summary?.max_drawdown) > 0 ? formatNumber((Number(report.summary?.return_ratio) || 0) / Number(report.summary?.max_drawdown), 2) : "n/a"],
  ]);

  renderEvents(events);
  renderTrades(trades);
  renderLogs(logs);
}

function renderCompare(payload) {
  const items = Array.isArray(payload.items) ? payload.items : [];
  compareShell.classList.toggle("is-empty", !items.length);
  compareEmpty.hidden = items.length > 0;
  compareView.hidden = !items.length;

  if (!items.length) {
    return;
  }

  const best = items.find((item) => item.run_id === payload.best_run_id) || items[0];
  compareHeadline.className = "status-card";
  compareHeadline.textContent = `最佳收益运行: ${best.run_id} · ${best.strategy_name} · 收益率 ${formatPercent(best.return_ratio)} · 最大回撤 ${formatPercent(best.max_drawdown)}`;

  const maxReturnMagnitude = Math.max(...items.map((item) => Math.abs(Number(item.return_ratio) || 0)), 0.0001);
  compareBars.innerHTML = items
    .map((item) => {
      const width = Math.max(6, (Math.abs(Number(item.return_ratio) || 0) / maxReturnMagnitude) * 100);
      const negative = Number(item.return_ratio) < 0 ? " is-negative" : "";
      return `
        <div class="compare-bar-row">
          <div class="compare-bar-label mono">${item.run_id}</div>
          <div class="compare-bar-track">
            <span class="compare-bar-fill${negative}" style="width:${width}%"></span>
          </div>
          <div class="compare-bar-value ${textClassForValue(item.return_ratio)}">${formatPercent(item.return_ratio)}</div>
        </div>
      `;
    })
    .join("");

  compareTableBody.innerHTML = items
    .map(
      (item) => `
        <tr>
          <td class="mono">${item.run_id}</td>
          <td>${item.strategy_name}</td>
          <td class="${textClassForValue(item.return_ratio)}">${formatPercent(item.return_ratio)}</td>
          <td class="text-negative">${formatPercent(item.max_drawdown)}</td>
          <td>${formatPercent(item.win_rate)}</td>
          <td>${formatInteger(item.total_orders)}</td>
          <td>${formatInteger(item.total_signals)}</td>
          <td>${formatPercent(item.signal_to_order_conversion)}</td>
        </tr>
      `
    )
    .join("");
}

async function showEvents(runId) {
  activeRunId = runId;
  renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
  const run = runCache.get(runId) || null;
  const payload = await request(`/backtest/runs/${runId}/events`);
  renderEvents(Array.isArray(payload.items) ? payload.items : []);
  reportShell.classList.remove("is-empty");
  reportEmpty.hidden = true;
  reportView.hidden = false;
  reportKicker.textContent = "Backtest Events";
  reportTitle.textContent = run ? `${run.strategy_name} · ${runId}` : runId;
  reportMeta.textContent = "仅展示事件时间线";
  reportStatus.textContent = run?.status || "unknown";
  reportStatus.className = `status-chip ${statusClass(run?.status)}`;
  reportGeneratedAt.textContent = run ? `更新时间 ${formatDateTime(run.updated_at)}` : "";
  summaryMetrics.innerHTML = "";
  reportOverview.innerHTML = "";
  orderStats.innerHTML = `<div class="empty-state empty-state-compact"><h3>未加载报告</h3><p>点击“查看报告”可加载完整报告卡片。</p></div>`;
  riskStats.innerHTML = "";
  renderEquityChart([]);
  tradesSection.hidden = true;
  tradesCount.textContent = "";
  tradesTableBody.innerHTML = "";
  renderLogs([]);
}

async function showReport(runId) {
  activeRunId = runId;
  renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
  const [report, events, trades, logs] = await Promise.all([
    request(`/backtest/runs/${runId}/report`),
    request(`/backtest/runs/${runId}/events`),
    request(`/backtest/runs/${runId}/trades`),
    request(`/backtest/runs/${runId}/logs`),
  ]);
  const run = runCache.get(runId) || null;
  renderReport(
    run,
    report,
    Array.isArray(events.items) ? events.items : [],
    Array.isArray(trades.items) ? trades.items : [],
    Array.isArray(logs.items) ? logs.items : []
  );
}

async function pingHealth() {
  try {
    const payload = await request("/healthz");
    setHtml(
      pingResult,
      `服务状态正常 · mode ${payload.mode} · Redis DB ${payload.redis_db} · MariaDB ${payload.mariadb_database || "n/a"} · ${formatDateTime(payload.timestamp)}`
    );
    pingResult.className = "status-card";
  } catch (error) {
    setStatusCard(pingResult, String(error), "error");
  }
}

function initDom() {
  apiBaseInput = document.querySelector("#apiBase");
  pingBtn = document.querySelector("#pingBtn");
  pingResult = document.querySelector("#pingResult");
  runForm = document.querySelector("#runForm");
  runResult = document.querySelector("#runResult");
  runsList = document.querySelector("#runsList");
  refreshRunsBtn = document.querySelector("#refreshRunsBtn");
  compareBtn = document.querySelector("#compareBtn");
  strategySelect = document.querySelector("#strategySelect");
  symbolsInput = document.querySelector("#symbolsInput");
  timeframeInput = document.querySelector("#timeframeInput");
  startTimeInput = document.querySelector("#startTimeInput");
  endTimeInput = document.querySelector("#endTimeInput");
  exitProfileSelect = document.querySelector("#exitProfileSelect");
  exitParams = document.querySelector("#exitParams");
  reportShell = document.querySelector("#reportShell");
  reportEmpty = document.querySelector("#reportEmpty");
  reportView = document.querySelector("#reportView");
  reportKicker = document.querySelector("#reportKicker");
  reportTitle = document.querySelector("#reportTitle");
  reportMeta = document.querySelector("#reportMeta");
  reportStatus = document.querySelector("#reportStatus");
  reportGeneratedAt = document.querySelector("#reportGeneratedAt");
  summaryMetrics = document.querySelector("#summaryMetrics");
  equityChart = document.querySelector("#equityChart");
  equityLegend = document.querySelector("#equityLegend");
  reportOverview = document.querySelector("#reportOverview");
  orderStats = document.querySelector("#orderStats");
  riskStats = document.querySelector("#riskStats");
  eventsCount = document.querySelector("#eventsCount");
  eventsTimeline = document.querySelector("#eventsTimeline");
  toggleTradesBtn = document.querySelector("#toggleTradesBtn");
  tradesSection = document.querySelector("#tradesSection");
  tradesCount = document.querySelector("#tradesCount");
  tradesTableBody = document.querySelector("#tradesTableBody");
  logsTimeline = document.querySelector("#logsTimeline");
  compareShell = document.querySelector("#compareShell");
  compareEmpty = document.querySelector("#compareEmpty");
  compareView = document.querySelector("#compareView");
  compareHeadline = document.querySelector("#compareHeadline");
  compareBars = document.querySelector("#compareBars");
  compareTableBody = document.querySelector("#compareTableBody");

  if (
    !apiBaseInput ||
    !pingBtn ||
    !pingResult ||
    !runForm ||
    !runResult ||
    !runsList ||
    !refreshRunsBtn ||
    !compareBtn ||
    !strategySelect ||
    !symbolsInput ||
    !timeframeInput ||
    !startTimeInput ||
    !endTimeInput ||
    !exitProfileSelect ||
    !exitParams ||
    !reportShell ||
    !reportEmpty ||
    !reportView ||
    !reportKicker ||
    !reportTitle ||
    !reportMeta ||
    !reportStatus ||
    !reportGeneratedAt ||
    !summaryMetrics ||
    !equityChart ||
    !equityLegend ||
    !reportOverview ||
    !orderStats ||
    !riskStats ||
    !eventsCount ||
    !eventsTimeline ||
    !toggleTradesBtn ||
    !tradesSection ||
    !tradesCount ||
    !tradesTableBody ||
    !logsTimeline ||
    !compareShell ||
    !compareEmpty ||
    !compareView ||
    !compareHeadline ||
    !compareBars ||
    !compareTableBody
  ) {
    throw new Error("frontend-backtest DOM initialization failed");
  }

  apiBaseInput.value = localStorage.getItem(API_BASE_STORAGE_KEY) || apiBaseInput.value;
  setDefaultDates();

  pingBtn.addEventListener("click", pingHealth);
  strategySelect.addEventListener("change", () => {
    applyStrategyDefaults();
  });
  exitProfileSelect.addEventListener("change", () => {
    renderExitParams(exitProfileSelect.value);
  });
  toggleTradesBtn.addEventListener("click", () => {
    const nextHidden = !tradesSection.hidden;
    tradesSection.hidden = nextHidden;
    toggleTradesBtn.textContent = nextHidden ? "Trade List" : "Hide Trades";
  });

  runForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const selectedValue = strategySelect.value;
    const strategy = strategyIndex.get(selectedValue);
    const strategyName = (strategy && (strategy.name || strategy.strategy_type)) || "strategy";
    const strategyId = strategy && strategy.id != null ? Number(strategy.id) : null;
    const payload = {
      strategy_id: strategyId,
      strategy_name: strategyName,
      symbols: String(symbolsInput.value || "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean),
      timeframe: String(timeframeInput.value || "1m").trim(),
      start_time: toRangeStartIso(startTimeInput.value),
      end_time: toRangeEndIso(endTimeInput.value),
      exit_profile: String(exitProfileSelect.value || "").trim() || null,
      parameters: readExitParams(),
    };
    if (!payload.start_time || !payload.end_time) {
      setStatusCard(runResult, "请先填写开始/结束时间。", "error");
      return;
    }
    try {
      const created = await request("/backtest/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const run = created.run;
      runCache.set(run.run_id, run);
      setStatusCard(
        runResult,
        `回测已完成 · ${run.strategy_name} · ${run.symbols.join(", ")} · ${run.timeframe} · Run ${run.run_id}`
      );
      await refreshRuns(run.run_id);
      await showReport(run.run_id);
    } catch (error) {
      setStatusCard(runResult, String(error), "error");
    }
  });

  refreshRunsBtn.addEventListener("click", async () => {
    await refreshRuns(activeRunId);
  });

  runsList.addEventListener("click", async (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) {
      return;
    }
    if (target.dataset.report) {
      try {
        await showReport(target.dataset.report);
      } catch (error) {
        setStatusCard(runResult, String(error), "error");
      }
      return;
    }
    if (target.dataset.events) {
      try {
        await showEvents(target.dataset.events);
      } catch (error) {
        setStatusCard(runResult, String(error), "error");
      }
    }
  });

  runsList.addEventListener("change", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLInputElement)) {
      return;
    }
    const runId = target.dataset.check;
    if (!runId) {
      return;
    }
    if (target.checked) {
      checkedRuns.add(runId);
    } else {
      checkedRuns.delete(runId);
    }
  });

  compareBtn.addEventListener("click", async () => {
    if (!checkedRuns.size) {
      compareShell.classList.add("is-empty");
      compareEmpty.hidden = false;
      compareView.hidden = true;
      compareHeadline.className = "status-card status-card-error";
      compareHeadline.textContent = "请先在运行列表中勾选至少一个 run。";
      return;
    }
    try {
      const payload = await request("/backtest/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_ids: Array.from(checkedRuns) }),
      });
      renderCompare(payload);
    } catch (error) {
      compareShell.classList.remove("is-empty");
      compareEmpty.hidden = true;
      compareView.hidden = false;
      compareHeadline.className = "status-card status-card-error";
      compareHeadline.textContent = String(error);
      compareBars.innerHTML = "";
      compareTableBody.innerHTML = "";
    }
  });

  detectBacktestCapabilities().then(() =>
    Promise.all([loadStrategies(), loadExitProfiles()]).then(() => refreshRuns())
  );
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initDom);
} else {
  initDom();
}
