let apiBaseInput = null;
let pingBtn = null;
let pingResult = null;
let runForm = null;
let runResult = null;
let runSubmitBtn = null;
let liveProgressPanel = null;
let liveProgressRun = null;
let liveProgressStats = null;
let liveProgressLogs = null;
let liveLogsPrevBtn = null;
let liveLogsNextBtn = null;
let liveLogsPageInfo = null;
let runsList = null;
let refreshRunsBtn = null;
let compareBtn = null;
let deleteRunsBtn = null;
let selectAllRunsBtn = null;
let strategySelect = null;
let symbolsInput = null;
let timeframeInput = null;
let startTimeInput = null;
let endTimeInput = null;
let exitProfileSelect = null;
let usePrecomputedInput = null;
let exitParams = null;
let backfillAction = null;
let backfillHint = null;
let backfillBtn = null;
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
let chartTooltip = null;
let chartModeCumulativeBtn = null;
let chartModeDailyBtn = null;
let reportOverview = null;
let orderStats = null;
let riskStats = null;
let tradesSection = null;
let tradesCount = null;
let tradesTableBody = null;
let tradesPrevBtn = null;
let tradesNextBtn = null;
let tradesPageInfo = null;
let tradesPageJumpInput = null;
let logsTimeline = null;
let logsPrevBtn = null;
let logsNextBtn = null;
let logsPageInfo = null;
let logsPageJumpInput = null;

let compareShell = null;
let compareEmpty = null;
let compareView = null;
let compareHeadline = null;
let compareBars = null;
let compareTableBody = null;

const API_BASE_STORAGE_KEY = "backtest_console_api_base";
const RUN_FORM_STORAGE_KEY = "backtest_console_run_form";
const checkedRuns = new Set();
const strategyIndex = new Map();
const strategyDetailCache = new Map();
const runCache = new Map();
let currentTrades = [];
let currentLogs = [];
let currentLiveProgressItems = [];
let exitProfiles = [];
let activeRunId = null;
let pendingBackfillPayload = null;
let lastRunSubmitAt = 0;
let currentChartMode = "cumulative";
let currentCurve = [];
let currentReport = null;
let runProgressSource = null;
let runProgressReconnectTimer = null;

const PAGINATION_PAGE_SIZE = 10;
let currentTradesPage = 1;
let currentLogsPage = 1;
let currentLiveLogsPage = 1;
let suppressRunFormPersistence = false;
let domInitialized = false;
let tradeSortField = "index";
let tradeSortDir = "asc";

const backtestCapabilities = {
  strategies: true,
  exitProfiles: true,
};

function apiBase() {
  const value = apiBaseInput.value.trim().replace(/\/+$/, "");
  localStorage.setItem(API_BASE_STORAGE_KEY, value);
  return value;
}

function saveRunFormState() {
  if (suppressRunFormPersistence || !strategySelect) {
    return;
  }
  const payload = {
    strategy_id: strategySelect.value || "",
    symbols: symbolsInput.value || "",
    timeframe: timeframeInput.value || "",
    start_time: startTimeInput.value || "",
    end_time: endTimeInput.value || "",
    exit_profile: exitProfileSelect.value || "",
    use_precomputed: Boolean(usePrecomputedInput.checked),
    parameters: readExitParams(),
  };
  localStorage.setItem(RUN_FORM_STORAGE_KEY, JSON.stringify(payload));
}

function formatContextValue(value) {
  if (value == null) {
    return "null";
  }
  if (Array.isArray(value)) {
    return value.map((item) => formatContextValue(item)).join(", ");
  }
  if (typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch (_error) {
      return String(value);
    }
  }
  return String(value);
}

function buildContextEntries(context) {
  const source = context && typeof context === "object" ? context : {};
  const detailParts = [];
  if (source.symbol) {
    detailParts.push(`symbol: ${source.symbol}`);
  }
  if (source.side) {
    detailParts.push(`side: ${String(source.side).toUpperCase()}`);
  }
  if (source.quantity != null || source.amount != null) {
    detailParts.push(`quantity: ${formatNumber(source.quantity ?? source.amount, 2)}`);
  }
  if (source.price != null || source.avg_fill_price != null) {
    detailParts.push(`price: ${formatNumber(source.avg_fill_price ?? source.price, 2)}`);
  }
  if (source.executed_at) {
    detailParts.push(`executed_at: ${formatDateTime(source.executed_at)}`);
  }
  if (source.current_position != null || source.position != null) {
    detailParts.push(`position: ${formatNumber(source.current_position ?? source.position, 2)}`);
  }
  Object.entries(source).forEach(([key, value]) => {
    if (
      [
        "symbol",
        "side",
        "quantity",
        "amount",
        "price",
        "avg_fill_price",
        "executed_at",
        "position",
        "current_position",
        "progress",
      ].includes(key)
    ) {
      return;
    }
    detailParts.push(`${key}: ${formatContextValue(value)}`);
  });
  return detailParts;
}

function formatRunDateRange(run) {
  return `${formatDate(run?.start_time)} - ${formatDate(run?.end_time)}`;
}

function formatRunParameters(run) {
  const values = run?.parameters && typeof run.parameters === "object" ? run.parameters : {};
  const parts = [];
  const profile = exitProfiles.find((item) => item.id === run?.exit_profile);
  if (profile) {
    parts.push(`Exit Profile: ${profile.name}`);
    profile.parameters.forEach((param) => {
      if (!(param.name in values)) {
        return;
      }
      const rawValue = values[param.name];
      if (rawValue == null || rawValue === "") {
        return;
      }
      const renderedValue =
        param.type === "boolean"
          ? (rawValue ? "Yes" : "No")
          : formatContextValue(rawValue);
      parts.push(`${param.label}: ${renderedValue}`);
    });
    return parts.join(" · ");
  }
  return "";
}

function loadRunFormState() {
  try {
    const raw = localStorage.getItem(RUN_FORM_STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (_error) {
    return null;
  }
}

function applyStoredExitParams(parameters) {
  const values = parameters && typeof parameters === "object" ? parameters : {};
  exitParams.querySelectorAll("input[data-param]").forEach((input) => {
    const name = input.dataset.param;
    if (!name || !(name in values)) {
      return;
    }
    if (input.dataset.type === "boolean") {
      input.checked = Boolean(values[name]);
      return;
    }
    input.value = values[name] == null ? "" : String(values[name]);
  });
}

async function request(path, options = {}) {
  const response = await fetch(`${apiBase()}${path}`, options);
  if (!response.ok) {
    const text = await response.text();
    let detail = text;
    try {
      detail = JSON.parse(text);
    } catch (_error) {
      detail = text;
    }
    const error = new Error(
      `${response.status} ${response.statusText}: ${typeof detail === "string" ? detail : detail?.detail?.message || text}`
    );
    error.detail = detail;
    throw error;
  }
  if (response.status === 204) {
    return null;
  }
  const text = await response.text();
  if (!text) {
    return null;
  }
  return JSON.parse(text);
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
    second: "2-digit",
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
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remain = seconds % 60;
  if (days > 0) {
    const dayHours = Math.floor((seconds % 86400) / 3600);
    if (minutes > 0) {
      return `${days}d ${dayHours}h ${minutes}m`;
    }
    return `${days}d ${dayHours}h`;
  }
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

function streamUrl(path) {
  return `${apiBase()}${path}`;
}

function formatRunProgressHeadline(run) {
  const strategyName = run?.strategy_name || "回测";
  const status = run?.status || "running";
  const progress = formatPercent(run?.progress || 0);
  const tradeCount = formatInteger(run?.live_trade_count || 0);
  const message = run?.status_message || "";
  return `${strategyName} · ${status} · ${progress} · 已闭合交易 ${tradeCount} 笔${message ? ` · ${message}` : ""}`;
}

function paginateItems(items, page, pageSize = PAGINATION_PAGE_SIZE) {
  const list = Array.isArray(items) ? items : [];
  const totalPages = Math.max(1, Math.ceil(list.length / pageSize));
  const safePage = Math.min(Math.max(1, page || 1), totalPages);
  const start = (safePage - 1) * pageSize;
  return {
    items: list.slice(start, start + pageSize),
    page: safePage,
    totalPages,
    total: list.length,
  };
}

function updatePaginationControls(prevBtn, nextBtn, infoNode, page, totalPages, total, label) {
  if (prevBtn) {
    prevBtn.disabled = page <= 1;
  }
  if (nextBtn) {
    nextBtn.disabled = page >= totalPages;
  }
  if (infoNode) {
    infoNode.textContent = `第 ${page} / ${totalPages} 页 · ${label} ${formatInteger(total)} 条`;
  }
}

function bindPageJump(input, getter, setter, renderer) {
  if (!input) {
    return;
  }
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") {
      return;
    }
    event.preventDefault();
    const value = Number(input.value);
    const totalPages = Math.max(1, Number(getter()) || 1);
    if (!Number.isFinite(value)) {
      input.value = "";
      return;
    }
    setter(Math.min(Math.max(1, Math.trunc(value)), totalPages));
    renderer();
  });
}

function renderLiveProgress(payload) {
  const run = payload?.run || {};
  const processed = Number(payload?.processed_bars ?? run?.processed_bars ?? 0);
  const total = Number(payload?.total_bars ?? run?.total_bars ?? 0);
  const tradeCount = Number(payload?.live_trade_count ?? run?.live_trade_count ?? 0);
  const ratio = Number(payload?.progress_ratio ?? run?.progress ?? 0);
  const currentBarTime = payload?.current_bar_time || run?.current_bar_time;
  const messages = Array.isArray(payload?.messages) ? payload.messages : [];
  const recentLogs = Array.isArray(payload?.recent_logs) ? payload.recent_logs : [];

  if (!liveProgressPanel) {
    return;
  }
  liveProgressPanel.hidden = false;
  liveProgressRun.textContent = `${run.strategy_name || "回测"} · ${run.run_id || ""}`;
  liveProgressStats.innerHTML = `
    <div class="live-progress-stat">
      <span class="live-progress-stat-label">百分比进度</span>
      <span class="live-progress-stat-value">${formatPercent(ratio)}</span>
    </div>
    <div class="live-progress-stat">
      <span class="live-progress-stat-label">已处理 K 线</span>
      <span class="live-progress-stat-value">${formatInteger(processed)} / ${formatInteger(total)}</span>
    </div>
    <div class="live-progress-stat">
      <span class="live-progress-stat-label">当前日期时间</span>
      <span class="live-progress-stat-value">${formatDateTime(currentBarTime)}</span>
    </div>
    <div class="live-progress-stat">
      <span class="live-progress-stat-label">已闭合交易</span>
      <span class="live-progress-stat-value">${formatInteger(tradeCount)}</span>
    </div>
  `;
  const filteredMessages = messages
    .map((item) => ({
      timestamp: item.timestamp,
      level: "info",
      message: item.message,
      context: { progress: item.progress },
    }))
    .filter((item) => item && item.message && !/已回放\s+\d+\/\d+\s+根\s*K\s*线/.test(item.message));
  currentLiveProgressItems = (recentLogs.length ? recentLogs : filteredMessages)
    .filter((item) => item && item.message)
    .sort((a, b) => new Date(b.timestamp || 0) - new Date(a.timestamp || 0));
  currentLiveLogsPage = 1;
  renderLiveProgressLogs();
}

function renderLiveProgressLogs() {
  const { items, page, totalPages, total } = paginateItems(currentLiveProgressItems, currentLiveLogsPage);
  currentLiveLogsPage = page;
  liveProgressLogs.innerHTML = items.length
    ? items
        .map(
          (item) => {
            const detailParts = buildContextEntries(item.context || {});
            return `
        <article class="timeline-item">
          <div class="timeline-stamp">${formatDateTime(item.timestamp)}</div>
          <div class="timeline-content">
            <div class="timeline-headline">${item.message}</div>
            <div class="timeline-meta">${item.level || "info"}${item.context?.progress != null ? ` · ${formatPercent(item.context.progress)}` : ""}</div>
            ${detailParts.length ? `<div class="timeline-meta">${detailParts.join(" · ")}</div>` : ""}
          </div>
        </article>
      `;
          }
        )
        .join("")
    : `<div class="empty-state empty-state-compact"><h3>等待进度推送</h3><p>后端将持续推送运行状态与日志。</p></div>`;
  updatePaginationControls(
    liveLogsPrevBtn,
    liveLogsNextBtn,
    liveLogsPageInfo,
    currentLiveLogsPage,
    totalPages,
    total,
    "日志"
  );
}

function setHtml(target, html) {
  target.innerHTML = html;
}

function hideBackfillAction() {
  pendingBackfillPayload = null;
  if (backfillAction) {
    backfillAction.hidden = true;
  }
  if (backfillHint) {
    backfillHint.textContent = "";
  }
}

function showBackfillAction(detail) {
  const payload = detail?.detail || detail;
  if (!payload || payload.code !== "local_data_missing") {
    hideBackfillAction();
    return;
  }
  pendingBackfillPayload = {
    symbol: Array.isArray(payload.symbols) ? payload.symbols[0] : symbolsInput.value.split(",")[0]?.trim(),
    timeframe: payload.timeframe || timeframeInput.value.trim() || "1m",
    start: payload.start || toRangeStartIso(startTimeInput.value),
    end: payload.end || toRangeEndIso(endTimeInput.value),
  };
  backfillHint.textContent = `本地缺少 ${pendingBackfillPayload.symbol} ${payload.source_timeframe || pendingBackfillPayload.timeframe} 数据。${payload.hint || "点击按钮执行 backfill 后再重试。"}`;
  backfillAction.hidden = false;
}

function setButtonState(button, label, disabled) {
  if (!button) {
    return;
  }
  button.textContent = label;
  button.disabled = disabled;
}


function updateSelectionActions() {
  const hasSelection = checkedRuns.size > 0;
  compareBtn.disabled = !hasSelection;
  deleteRunsBtn.disabled = !hasSelection;
  if (selectAllRunsBtn) {
    const totalRuns = runsList ? runsList.querySelectorAll('input[data-check]').length : 0;
    selectAllRunsBtn.disabled = totalRuns === 0;
    selectAllRunsBtn.textContent = totalRuns > 0 && checkedRuns.size === totalRuns ? "取消全选" : "全选";
  }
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
    if (param.type === "boolean") {
      wrapper.innerHTML = `
        <span>${param.label}</span>
        <input
          data-param="${param.name}"
          data-type="${param.type}"
          type="checkbox"
          ${param.default_value ? "checked" : ""}
        />
      `;
    } else {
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
    }
    exitParams.appendChild(wrapper);
  });
  if (!suppressRunFormPersistence) {
    saveRunFormState();
  }
}

function readExitParams() {
  const params = {};
  exitParams.querySelectorAll("input[data-param]").forEach((input) => {
    const name = input.dataset.param;
    if (!name) {
      return;
    }
    if (input.dataset.type === "boolean") {
      params[name] = Boolean(input.checked);
      return;
    }
    const raw = input.value.trim();
    if (!raw) {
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
        { name: "max_position", label: "Max Position", type: "number", default_value: "" },
        { name: "allow_add_ons", label: "Allow Add-ons", type: "boolean", default_value: true },
        { name: "trade_quantity", label: "Trade Quantity", type: "number", default_value: 1 },
      ],
    },
    {
      id: "atr",
      name: "ATR",
      parameters: [
        { name: "atr_period", label: "ATR Period", type: "number", default_value: 14 },
        { name: "atr_mult", label: "ATR Multiplier", type: "number", default_value: 2 },
        { name: "max_position", label: "Max Position", type: "number", default_value: "" },
        { name: "allow_add_ons", label: "Allow Add-ons", type: "boolean", default_value: true },
        { name: "trade_quantity", label: "Trade Quantity", type: "number", default_value: 1 },
      ],
    },
    {
      id: "trail_atr",
      name: "追踪 ATR",
      parameters: [
        { name: "atr_period", label: "ATR Period", type: "number", default_value: 14 },
        { name: "atr_mult", label: "ATR Multiplier", type: "number", default_value: 2 },
        { name: "max_position", label: "Max Position", type: "number", default_value: "" },
        { name: "allow_add_ons", label: "Allow Add-ons", type: "boolean", default_value: true },
        { name: "trade_quantity", label: "Trade Quantity", type: "number", default_value: 1 },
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
  const stored = loadRunFormState();
  const storedStrategyId = stored && typeof stored.strategy_id === "string" ? stored.strategy_id : "";
  strategySelect.value = strategyIndex.has(storedStrategyId)
    ? storedStrategyId
    : strategySelect.options[0]?.value || "";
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
  const stored = loadRunFormState();
  const storedProfile = stored && typeof stored.exit_profile === "string" ? stored.exit_profile : "";
  suppressRunFormPersistence = true;
  exitProfileSelect.value = exitProfiles.some((profile) => profile.id === storedProfile)
    ? storedProfile
    : exitProfiles[0]?.id || "";
  renderExitParams(exitProfileSelect.value);
  applyStoredExitParams(stored?.parameters);
  suppressRunFormPersistence = false;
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
  if (symbols.length && !symbolsInput.value.trim()) {
    symbolsInput.value = symbols.join(",");
  }
  const timeframe = resolveTimeframe(parameters, definitions);
  if (typeof timeframe === "string" && timeframe.trim() && !timeframeInput.value.trim()) {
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

function restoreRunFormState() {
  const stored = loadRunFormState();
  if (!stored) {
    return;
  }
  suppressRunFormPersistence = true;
  if (typeof stored.symbols === "string") {
    symbolsInput.value = stored.symbols;
  }
  if (typeof stored.timeframe === "string") {
    timeframeInput.value = stored.timeframe;
  }
  if (typeof stored.start_time === "string" && stored.start_time) {
    startTimeInput.value = stored.start_time;
  }
  if (typeof stored.end_time === "string" && stored.end_time) {
    endTimeInput.value = stored.end_time;
  }
  usePrecomputedInput.checked = Boolean(stored.use_precomputed);
  if (typeof stored.exit_profile === "string" && stored.exit_profile) {
    exitProfileSelect.value = stored.exit_profile;
    renderExitParams(exitProfileSelect.value);
    applyStoredExitParams(stored.parameters);
  }
  suppressRunFormPersistence = false;
  saveRunFormState();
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
    const runParameters = formatRunParameters(run);
    const pnl = Number(run.total_pnl);
    const winRate = Number(run.win_rate);
    const hasPnl = Number.isFinite(pnl);
    const hasWinRate = Number.isFinite(winRate);
    const statusLine =
      run.status === "completed"
        ? ""
        : run.status_message || `进度 ${formatPercent(run.progress || 0)} · 已闭合交易 ${formatInteger(run.live_trade_count || 0)} 笔`;
    li.innerHTML = `
      <div class="run-item-head">
        <input type="checkbox" data-check="${run.run_id}" ${checked} />
        <div>
          <div class="run-item-title mono">${run.run_id}</div>
          <div class="run-item-subtitle">${run.strategy_name || "strategy"}</div>
        </div>
        <div class="run-item-stats">
          <div class="run-item-stat">
            <span class="run-item-stat-value ${hasPnl ? textClassForValue(pnl) : ""}">${hasPnl ? formatMoney(pnl) : "n/a"}</span>
          </div>
          <div class="run-item-stat">
            <span class="run-item-stat-value ${hasWinRate ? textClassForValue(winRate - 0.5) : ""}">${hasWinRate ? formatPercent(winRate) : "n/a"}</span>
          </div>
        </div>
      </div>
      <div class="run-item-meta">
        <span class="meta-pill">${symbols}</span>
        <span class="meta-pill">${run.timeframe || "n/a"}</span>
        <span class="status-chip ${statusClass(run.status)}">${run.status || "unknown"}</span>
      </div>
      <div class="run-item-subtitle">日期范围: ${formatRunDateRange(run)}</div>
      ${runParameters ? `<div class="run-item-subtitle run-item-params">参数: ${runParameters}</div>` : ""}
      ${statusLine ? `<div class="run-item-subtitle">${statusLine}</div>` : ""}
      <div class="run-item-actions">
        <button data-report="${run.run_id}" type="button">查看报告</button>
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
    updateSelectionActions();
    if (!activeRunId && items.length > 0) {
      const preferred =
        items.find((item) => item.run_id === preferredRunId) ||
        items.find((item) => item.status !== "failed") ||
        items[0];
      await showReport(preferred.run_id);
      return;
    }
    if (activeRunId) {
      renderRunList(items);
      const activeRun = items.find((item) => item.run_id === activeRunId);
      if (activeRun) {
        setStatusCard(
          runResult,
          formatRunProgressHeadline(activeRun),
          activeRun.status === "failed" ? "error" : "muted",
        );
      }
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
    metricCard("总PnL", formatMoney(summary.total_pnl), "closed trades"),
    metricCard("总收益率", formatPercent(summary.return_ratio), "return_ratio", textClassForValue(summary.return_ratio)),
    metricCard("最大回撤", formatPercent(summary.max_drawdown), "max_drawdown", "metric-negative"),
    metricCard("利润因子", formatNumber(summary.profit_factor, 2), "profit_factor"),
    metricCard("胜率", formatPercent(order.win_rate), `胜 ${formatInteger(order.wins)} / 负 ${formatInteger(order.losses)}`),
    metricCard("平均单笔", formatMoney(summary.avg_pnl), "avg_pnl"),
    metricCard("订单数", formatInteger(order.total_orders), `信号 ${formatInteger(order.total_signals)}`),
    metricCard("平均持仓", formatDurationSeconds(summary.avg_holding_seconds), "avg_holding"),
    metricCard("平均日交易", formatNumber(summary.avg_daily_trades, 2), "avg_daily_trades"),
    metricCard("风控阻断", formatInteger(risk.blocked_by_risk), "blocked_by_risk"),
    metricCard("信号转化率", formatPercent(conversion.signal_to_order_conversion), "signal_to_order_conversion"),
  ].join("");
}

function getTradeSortValue(trade, index) {
  switch (tradeSortField) {
    case "index":
      return index + 1;
    case "side":
      return String(trade.side || "");
    case "position":
      return Number(trade.position ?? trade.quantity) || 0;
    case "entry_time":
      return new Date(trade.entry_time || 0).valueOf();
    case "entry_price":
      return Number(trade.entry_price) || 0;
    case "exit_time":
      return new Date(trade.exit_time || 0).valueOf();
    case "exit_price":
      return Number(trade.exit_price) || 0;
    case "holding":
      return Number(trade.holding_seconds) || 0;
    case "pnl":
      return Number(trade.pnl) || 0;
    case "mae":
      return Number(trade.mae) || 0;
    case "mfe":
      return Number(trade.mfe) || 0;
    case "reason":
      return String(trade.exit_reason || "");
    default:
      return index + 1;
  }
}

function getSortedTrades() {
  const withIndex = currentTrades.map((trade, index) => ({ trade, index }));
  const dir = tradeSortDir === "asc" ? 1 : -1;
  withIndex.sort((left, right) => {
    const a = getTradeSortValue(left.trade, left.index);
    const b = getTradeSortValue(right.trade, right.index);
    if (typeof a === "string" || typeof b === "string") {
      return String(a).localeCompare(String(b), "zh-CN") * dir;
    }
    if (a < b) {
      return -1 * dir;
    }
    if (a > b) {
      return 1 * dir;
    }
    return left.index - right.index;
  });
  return withIndex.map((item) => item.trade);
}

function updateTradeSortHeaders() {
  document.querySelectorAll("th[data-sort]").forEach((element) => {
    const field = element.dataset.sort;
    const base = String(element.dataset.label || element.textContent || "").replace(/[ ↑↓]+$/, "");
    element.dataset.label = base;
    element.style.cursor = "pointer";
    element.textContent =
      field === tradeSortField ? `${base}${tradeSortDir === "asc" ? " ↑" : " ↓"}` : base;
  });
}

function sortTrades(field) {
  if (tradeSortField === field) {
    tradeSortDir = tradeSortDir === "asc" ? "desc" : "asc";
  } else {
    tradeSortField = field;
    tradeSortDir = ["pnl", "mfe"].includes(field) ? "desc" : "asc";
  }
  renderTradesPage();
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

function buildDailyCurve(curve) {
  const byDay = new Map();
  curve.forEach((item) => {
    const day = item.date || formatDate(item.timestamp);
    const bucket = byDay.get(day) || {
      date: day,
      timestamp: item.timestamp,
      pnl: 0,
      drawdown: 0,
      equity: Number(item.equity) || 0,
    };
    bucket.pnl += Number(item.pnl) || 0;
    bucket.drawdown = Math.max(bucket.drawdown, Number(item.drawdown) || 0);
    bucket.equity = Number(item.equity) || bucket.equity;
    byDay.set(day, bucket);
  });
  return Array.from(byDay.values());
}

function buildCumulativeCurve(curve, initialCash) {
  return (Array.isArray(curve) ? curve : []).map((item) => ({
    ...item,
    cumulative_pnl: Number(item.equity) - Number(initialCash || 0),
  }));
}

function renderEquityChart(curve, mode = currentChartMode) {
  currentCurve = Array.isArray(curve) ? curve : [];
  currentChartMode = mode;
  chartModeCumulativeBtn.classList.toggle("status-chip", mode === "cumulative");
  chartModeDailyBtn.classList.toggle("status-chip", mode === "daily");

  if (!currentCurve.length) {
    equityChart.innerHTML = `<div class="empty-state empty-state-compact"><h3>暂无权益曲线</h3><p>当前报告没有 ` + "`pnl_curve`" + ` 数据。</p></div>`;
    equityLegend.innerHTML = "";
    chartTooltip.hidden = true;
    return;
  }

  const source =
    mode === "daily"
      ? buildDailyCurve(currentCurve)
      : buildCumulativeCurve(currentCurve, currentReport?.summary?.initial_cash || 0);
  const width = 900;
  const height = 300;
  const padding = 30;
  const equityValues = source.map((item) =>
    mode === "daily" ? Number(item.pnl) || 0 : Number(item.cumulative_pnl) || 0
  );
  const drawdownValues = source.map((item) => -Math.abs(Number(item.drawdown) || 0));
  const allValues = [...equityValues, ...drawdownValues, 0];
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
    padding + (index / Math.max(source.length - 1, 1)) * (width - padding * 2);
  const yForValue = (value) => {
    const range = maxValue - minValue || 1;
    const normalized = (value - minValue) / range;
    return height - padding - normalized * (height - padding * 2);
  };
  const labelIndexes = Array.from(
    new Set([0, Math.floor((source.length - 1) / 2), source.length - 1].filter((index) => index >= 0))
  );
  const axisLabels = labelIndexes
    .map((index) => {
      const item = source[index];
      return `<text x="${xForIndex(index).toFixed(2)}" y="${height - 6}" text-anchor="middle" class="chart-axis-label">${formatDate(item.timestamp || item.date)}</text>`;
    })
    .join("");
  const pointCircles = source
    .map((item, index) => {
      const x = xForIndex(index);
      return `
        <circle class="chart-point" data-index="${index}" data-kind="primary" cx="${x.toFixed(2)}" cy="${yForValue(equityValues[index]).toFixed(2)}" r="4" fill="#1569d6"></circle>
        <circle class="chart-point" data-index="${index}" data-kind="drawdown" cx="${x.toFixed(2)}" cy="${yForValue(drawdownValues[index]).toFixed(2)}" r="3.5" fill="#c2410c"></circle>
      `;
    })
    .join("");
  const pointLabels = source
    .filter((_, index) => labelIndexes.includes(index))
    .map((item, index) => {
      const originalIndex = labelIndexes[index];
      const x = xForIndex(originalIndex);
      const y = yForValue(drawdownValues[originalIndex]);
      return `<text x="${x.toFixed(2)}" y="${Math.min(height - 34, y - 8).toFixed(2)}" text-anchor="middle" class="chart-point-label">${mode === "daily" ? "日PnL" : "累计PnL"} ${formatMoney(equityValues[originalIndex])}</text>`;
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
    <span class="chart-legend-item"><span class="chart-swatch" style="background:#1569d6"></span>${mode === "daily" ? "日PnL" : "累计PnL"} ${formatMoney(lastEquity)}</span>
    <span class="chart-legend-item"><span class="chart-swatch" style="background:#c2410c"></span>最大曲线回撤 ${formatMoney(Math.abs(worstDrawdown))}</span>
    <span class="chart-legend-item">样本点 ${formatInteger(source.length)}</span>
  `;

  equityChart.querySelectorAll(".chart-point").forEach((point) => {
    point.addEventListener("mouseenter", (event) => {
      const index = Number(event.target.dataset.index || 0);
      const item = source[index];
      chartTooltip.hidden = false;
      chartTooltip.style.left = `${Math.min(width - 210, xForIndex(index) / 900 * equityChart.clientWidth)}px`;
      chartTooltip.style.top = `${Math.max(8, (Number(event.target.getAttribute("cy")) / 300) * equityChart.clientHeight - 72)}px`;
      chartTooltip.innerHTML = `
        <div>${formatDate(item.timestamp || item.date)}</div>
        <div>${mode === "daily" ? "日PnL" : "累计PnL"}: ${formatMoney(equityValues[index])}</div>
        <div>Drawdown: ${formatMoney(Math.abs(drawdownValues[index]))}</div>
      `;
    });
    point.addEventListener("mouseleave", () => {
      chartTooltip.hidden = true;
    });
  });
}

function renderTrades(trades) {
  currentTrades = Array.isArray(trades) ? trades : [];
  currentTradesPage = 1;
  renderTradesPage();
}

function renderTradesPage() {
  const sortedTrades = getSortedTrades();
  const { items, page, totalPages, total } = paginateItems(sortedTrades, currentTradesPage);
  currentTradesPage = page;
  if (tradesPageJumpInput) {
    tradesPageJumpInput.value = "";
    tradesPageJumpInput.placeholder = `1-${totalPages}`;
  }
  tradesCount.textContent = `${formatInteger(total)} 笔已配对成交`;
  if (!items.length) {
    tradesTableBody.innerHTML = `<tr><td colspan="12">暂无成交订单</td></tr>`;
    updatePaginationControls(tradesPrevBtn, tradesNextBtn, tradesPageInfo, 1, 1, 0, "成交");
    return;
  }
  updateTradeSortHeaders();
  const offset = (currentTradesPage - 1) * PAGINATION_PAGE_SIZE;
  tradesTableBody.innerHTML = items
    .map(
      (trade, index) => `
        <tr>
          <td>${offset + index + 1}</td>
          <td>${trade.side}</td>
          <td>${formatNumber(trade.position ?? trade.quantity, 2)}</td>
          <td>${formatDateTime(trade.entry_time)}</td>
          <td>${formatNumber(trade.entry_price, 4)}</td>
          <td>${formatDateTime(trade.exit_time)}</td>
          <td>${formatNumber(trade.exit_price, 4)}</td>
          <td>${formatDurationSeconds(trade.holding_seconds)}</td>
          <td class="${textClassForValue(trade.pnl)}">${formatMoney(trade.pnl)}</td>
          <td>${trade.mae == null ? "n/a" : formatMoney(trade.mae)}</td>
          <td>${trade.mfe == null ? "n/a" : formatMoney(trade.mfe)}</td>
          <td>${trade.exit_reason || "n/a"}</td>
        </tr>
      `
    )
    .join("");
  updatePaginationControls(
    tradesPrevBtn,
    tradesNextBtn,
    tradesPageInfo,
    currentTradesPage,
    totalPages,
    total,
    "成交"
  );
}

function renderLogs(logs) {
  currentLogs = Array.isArray(logs) ? logs : [];
  currentLogsPage = 1;
  renderLogsPage();
}

function renderLogsPage() {
  const { items, page, totalPages, total } = paginateItems(currentLogs, currentLogsPage);
  currentLogsPage = page;
  if (logsPageJumpInput) {
    logsPageJumpInput.value = "";
    logsPageJumpInput.placeholder = `1-${totalPages}`;
  }
  if (!items.length) {
    logsTimeline.innerHTML = `<div class="empty-state empty-state-compact"><h3>暂无日志</h3><p>当前 run 没有可展示的最近 7 天日志。</p></div>`;
    updatePaginationControls(logsPrevBtn, logsNextBtn, logsPageInfo, 1, 1, 0, "日志");
    return;
  }
  logsTimeline.innerHTML = items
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
              ${buildContextEntries(entry.context || {})
                .map((value) => `<span>${value}</span>`)
                .join("")}
            </div>
          </div>
        </div>
      `
    )
    .join("");
  updatePaginationControls(
    logsPrevBtn,
    logsNextBtn,
    logsPageInfo,
    currentLogsPage,
    totalPages,
    total,
    "日志"
  );
}

function renderReport(run, report, trades, logs) {
  renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
  currentReport = report;
  reportShell.classList.remove("is-empty");
  reportEmpty.hidden = true;
  reportView.hidden = false;
  reportKicker.textContent = "Backtest Report";
  reportTitle.textContent = `${report.strategy_name || "strategy"} · ${(report.symbols || []).join(", ") || "n/a"}`;
  reportMeta.textContent = `Timeframe ${report.timeframe || "n/a"} · Run ${report.run_id}`;
  reportStatus.textContent = report.status || "unknown";
  reportStatus.className = `status-chip ${statusClass(report.status)}`;
  reportGeneratedAt.textContent = `生成时间 ${formatDateTime(report.generated_at)}`;
  tradesSection.hidden = false;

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
    ["总盈利", formatMoney(report.summary?.gross_profit)],
    ["总亏损", formatMoney(-Math.abs(Number(report.summary?.gross_loss) || 0))],
  ]);

  const risk = report.risk_stats || {};
  const conversion = report.conversion_stats || {};
  renderStatList(riskStats, [
    ["风险阻断次数", formatInteger(risk.blocked_by_risk)],
    ["平均持仓时长", formatDurationSeconds(risk.avg_holding_seconds)],
    ["信号到订单转化率", formatPercent(conversion.signal_to_order_conversion)],
    ["收益/回撤比", Number(report.summary?.max_drawdown) > 0 ? formatNumber((Number(report.summary?.return_ratio) || 0) / Number(report.summary?.max_drawdown), 2) : "n/a"],
    ["平均仓位", formatNumber(report.summary?.avg_position_size, 2)],
    ["中位仓位", formatNumber(report.summary?.median_position_size, 2)],
    ["Sharpe", formatNumber(report.summary?.sharpe_ratio, 2)],
  ]);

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

function clearReportView(run = null) {
  currentReport = null;
  reportShell.classList.remove("is-empty");
  reportEmpty.hidden = true;
  reportView.hidden = false;
  reportKicker.textContent = "Backtest Report";
  reportTitle.textContent = run ? `${run.strategy_name || "回测"} · ${run.run_id}` : "报告生成中";
  reportMeta.textContent = run?.status_message || "回测尚未完成，报告内容会在任务完成后自动刷新。";
  reportStatus.textContent = run?.status || "running";
  reportStatus.className = `status-chip ${statusClass(run?.status)}`;
  reportGeneratedAt.textContent = run ? `更新时间 ${formatDateTime(run.updated_at)}` : "";
  summaryMetrics.innerHTML = "";
  reportOverview.innerHTML = "";
  orderStats.innerHTML = `<div class="empty-state empty-state-compact"><h3>报告生成中</h3><p>${run?.status_message || "正在等待回测任务完成。"}</p></div>`;
  riskStats.innerHTML = "";
  renderEquityChart([]);
  tradesSection.hidden = false;
  tradesCount.textContent = "";
  tradesTableBody.innerHTML = "";
  renderLogs([]);
}

async function showReport(runId) {
  activeRunId = runId;
  renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
  const runResponse = await request(`/backtest/runs/${runId}`);
  const run = runResponse?.run || runCache.get(runId) || runResponse;
  runCache.set(runId, run);
  if (run.status !== "completed") {
    subscribeRunProgress(runId);
    clearReportView(run);
    setStatusCard(
      runResult,
      formatRunProgressHeadline(run),
    );
    return;
  }
  const [report, trades, logs] = await Promise.all([
    request(`/backtest/runs/${runId}/report`),
    request(`/backtest/runs/${runId}/trades`),
    request(`/backtest/runs/${runId}/logs`),
  ]);
  stopRunProgressStream();
  renderReport(
    run,
    report,
    Array.isArray(trades.items) ? trades.items : [],
    Array.isArray(logs.items) ? logs.items : []
  );
}

function subscribeRunProgress(runId) {
  stopRunProgressStream();
  const source = new EventSource(streamUrl(`/backtest/runs/${runId}/stream`));
  source._runId = runId;
  runProgressSource = source;
  source.addEventListener("progress", async (event) => {
    const payload = JSON.parse(event.data);
    const run = payload.run || {};
    runCache.set(runId, run);
    renderLiveProgress(payload);
    renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
    setStatusCard(
      runResult,
      formatRunProgressHeadline(run),
      run.status === "failed" ? "error" : "muted",
    );
  });
  source.addEventListener("done", async (event) => {
    const payload = JSON.parse(event.data);
    const run = payload.run || {};
    runCache.set(runId, run);
    renderLiveProgress(payload);
    stopRunProgressStream();
    setButtonState(runSubmitBtn, "启动回测", false);
    await refreshRuns(run.run_id);
    if (run.status === "completed") {
      await showReport(run.run_id);
    } else if (activeRunId === run.run_id) {
      clearReportView(run);
    }
  });
  source.onerror = () => {
    if (runProgressSource !== source) {
      return;
    }
    source.close();
    runProgressSource = null;
    setStatusCard(runResult, "进度流连接中断，正在重连。", "error");
    if (runProgressReconnectTimer) {
      clearTimeout(runProgressReconnectTimer);
    }
    runProgressReconnectTimer = setTimeout(async () => {
      if (activeRunId !== runId) {
        return;
      }
      try {
        const refreshed = await request(`/backtest/runs/${runId}`);
        const run = refreshed.run || {};
        runCache.set(runId, run);
        renderRunList(Array.from(runCache.values()).sort((a, b) => new Date(b.created_at) - new Date(a.created_at)));
        setStatusCard(
          runResult,
          formatRunProgressHeadline(run),
          run.status === "failed" ? "error" : "muted",
        );
        if (run.status === "completed" || run.status === "failed") {
          if (run.status === "completed") {
            await showReport(runId);
          }
          return;
        }
      } catch (error) {
        setStatusCard(runResult, `进度重连失败: ${String(error)}`, "error");
      }
      subscribeRunProgress(runId);
    }, 1500);
  };
}

function stopRunProgressStream() {
  if (runProgressReconnectTimer) {
    clearTimeout(runProgressReconnectTimer);
    runProgressReconnectTimer = null;
  }
  if (runProgressSource) {
    runProgressSource.close();
    runProgressSource = null;
  }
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
  if (domInitialized) {
    return;
  }
  domInitialized = true;
  apiBaseInput = document.querySelector("#apiBase");
  pingBtn = document.querySelector("#pingBtn");
  pingResult = document.querySelector("#pingResult");
  runForm = document.querySelector("#runForm");
  runResult = document.querySelector("#runResult");
  runSubmitBtn = document.querySelector("#runSubmitBtn");
  liveProgressPanel = document.querySelector("#liveProgressPanel");
  liveProgressRun = document.querySelector("#liveProgressRun");
  liveProgressStats = document.querySelector("#liveProgressStats");
  liveProgressLogs = document.querySelector("#liveProgressLogs");
  liveLogsPrevBtn = document.querySelector("#liveLogsPrevBtn");
  liveLogsNextBtn = document.querySelector("#liveLogsNextBtn");
  liveLogsPageInfo = document.querySelector("#liveLogsPageInfo");
  runsList = document.querySelector("#runsList");
  refreshRunsBtn = document.querySelector("#refreshRunsBtn");
  compareBtn = document.querySelector("#compareBtn");
  deleteRunsBtn = document.querySelector("#deleteRunsBtn");
  selectAllRunsBtn = document.querySelector("#selectAllRunsBtn");
  strategySelect = document.querySelector("#strategySelect");
  symbolsInput = document.querySelector("#symbolsInput");
  timeframeInput = document.querySelector("#timeframeInput");
  startTimeInput = document.querySelector("#startTimeInput");
  endTimeInput = document.querySelector("#endTimeInput");
  exitProfileSelect = document.querySelector("#exitProfileSelect");
  usePrecomputedInput = document.querySelector("#usePrecomputedInput");
  exitParams = document.querySelector("#exitParams");
  backfillAction = document.querySelector("#backfillAction");
  backfillHint = document.querySelector("#backfillHint");
  backfillBtn = document.querySelector("#backfillBtn");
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
  chartTooltip = document.querySelector("#chartTooltip");
  chartModeCumulativeBtn = document.querySelector("#chartModeCumulativeBtn");
  chartModeDailyBtn = document.querySelector("#chartModeDailyBtn");
  reportOverview = document.querySelector("#reportOverview");
  orderStats = document.querySelector("#orderStats");
  riskStats = document.querySelector("#riskStats");
  tradesSection = document.querySelector("#tradesSection");
  tradesCount = document.querySelector("#tradesCount");
  tradesTableBody = document.querySelector("#tradesTableBody");
  tradesPrevBtn = document.querySelector("#tradesPrevBtn");
  tradesNextBtn = document.querySelector("#tradesNextBtn");
  tradesPageInfo = document.querySelector("#tradesPageInfo");
  tradesPageJumpInput = document.querySelector("#tradesPageJumpInput");
  logsTimeline = document.querySelector("#logsTimeline");
  logsPrevBtn = document.querySelector("#logsPrevBtn");
  logsNextBtn = document.querySelector("#logsNextBtn");
  logsPageInfo = document.querySelector("#logsPageInfo");
  logsPageJumpInput = document.querySelector("#logsPageJumpInput");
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
    !runSubmitBtn ||
    !liveProgressPanel ||
    !liveProgressRun ||
    !liveProgressStats ||
    !liveProgressLogs ||
    !liveLogsPrevBtn ||
    !liveLogsNextBtn ||
    !liveLogsPageInfo ||
    !runsList ||
    !refreshRunsBtn ||
    !compareBtn ||
    !deleteRunsBtn ||
    !selectAllRunsBtn ||
    !strategySelect ||
    !symbolsInput ||
    !timeframeInput ||
    !startTimeInput ||
    !endTimeInput ||
    !exitProfileSelect ||
    !usePrecomputedInput ||
    !exitParams ||
    !backfillAction ||
    !backfillHint ||
    !backfillBtn ||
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
    !chartTooltip ||
    !chartModeCumulativeBtn ||
    !chartModeDailyBtn ||
    !reportOverview ||
    !orderStats ||
    !riskStats ||
    !tradesSection ||
    !tradesCount ||
    !tradesTableBody ||
    !tradesPrevBtn ||
    !tradesNextBtn ||
    !tradesPageInfo ||
    !tradesPageJumpInput ||
    !logsTimeline ||
    !logsPrevBtn ||
    !logsNextBtn ||
    !logsPageInfo ||
    !logsPageJumpInput ||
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
  updateSelectionActions();

  pingBtn.addEventListener("click", pingHealth);
  strategySelect.addEventListener("change", () => {
    symbolsInput.value = "";
    timeframeInput.value = "";
    applyStrategyDefaults().finally(() => {
      saveRunFormState();
    });
  });
  exitProfileSelect.addEventListener("change", () => {
    renderExitParams(exitProfileSelect.value);
    saveRunFormState();
  });
  [symbolsInput, timeframeInput, startTimeInput, endTimeInput].forEach((input) => {
    input.addEventListener("input", saveRunFormState);
    input.addEventListener("change", saveRunFormState);
  });
  usePrecomputedInput.addEventListener("change", saveRunFormState);
  exitParams.addEventListener("input", (event) => {
    const target = event.target;
    if (target instanceof HTMLInputElement && target.dataset.param) {
      saveRunFormState();
    }
  });
  backfillBtn.addEventListener("click", async () => {
    if (!pendingBackfillPayload) {
      return;
    }
    try {
      backfillBtn.disabled = true;
      const payload = await request("/backtest/backfill", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(pendingBackfillPayload),
      });
      setStatusCard(
        runResult,
        `Backfill 已启动 · PID ${payload.pid ?? "n/a"} · ${pendingBackfillPayload.symbol} · ${payload.source_timeframe}`
      );
      backfillHint.textContent = `Backfill 已触发，目标目录 ${payload.output_dir}。数据落盘后重新点击“启动回测”。`;
    } catch (error) {
      setStatusCard(runResult, String(error), "error");
    } finally {
      backfillBtn.disabled = false;
    }
  });
  chartModeCumulativeBtn.addEventListener("click", () => {
    renderEquityChart(currentCurve, "cumulative");
  });
  chartModeDailyBtn.addEventListener("click", () => {
    renderEquityChart(currentCurve, "daily");
  });
  liveLogsPrevBtn.addEventListener("click", () => {
    if (currentLiveLogsPage <= 1) {
      return;
    }
    currentLiveLogsPage -= 1;
    renderLiveProgressLogs();
  });
  liveLogsNextBtn.addEventListener("click", () => {
    currentLiveLogsPage += 1;
    renderLiveProgressLogs();
  });
  tradesPrevBtn.addEventListener("click", () => {
    if (currentTradesPage <= 1) {
      return;
    }
    currentTradesPage -= 1;
    renderTradesPage();
  });
  tradesNextBtn.addEventListener("click", () => {
    currentTradesPage += 1;
    renderTradesPage();
  });
  logsPrevBtn.addEventListener("click", () => {
    if (currentLogsPage <= 1) {
      return;
    }
    currentLogsPage -= 1;
    renderLogsPage();
  });
  logsNextBtn.addEventListener("click", () => {
    currentLogsPage += 1;
    renderLogsPage();
  });
  bindPageJump(
    tradesPageJumpInput,
    () => Math.ceil(currentTrades.length / PAGINATION_PAGE_SIZE),
    (value) => {
      currentTradesPage = value;
    },
    renderTradesPage
  );
  bindPageJump(
    logsPageJumpInput,
    () => Math.ceil(currentLogs.length / PAGINATION_PAGE_SIZE),
    (value) => {
      currentLogsPage = value;
    },
    renderLogsPage
  );
  document.querySelectorAll("th[data-sort]").forEach((element) => {
    element.addEventListener("click", () => {
      const field = element.dataset.sort;
      if (field) {
        sortTrades(field);
      }
    });
  });

  runForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    saveRunFormState();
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
      use_precomputed: Boolean(usePrecomputedInput.checked),
      parameters: readExitParams(),
    };
    if (!payload.start_time || !payload.end_time) {
      setStatusCard(runResult, "请先填写开始/结束时间。", "error");
      return;
    }
    const now = Date.now();
    if (now - lastRunSubmitAt < 3000) {
      setStatusCard(runResult, "请勿连续点击，3 秒后再试。", "error");
      return;
    }
    try {
      hideBackfillAction();
      lastRunSubmitAt = now;
      setButtonState(runSubmitBtn, "回测运行中...", true);
      setStatusCard(runResult, "回测请求已提交，任务正在排队并准备回放本地数据。");
      const created = await request("/backtest/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      saveRunFormState();
      const run = created.run;
      runCache.set(run.run_id, run);
      setStatusCard(
        runResult,
        `回测任务已创建 · ${run.strategy_name} · ${run.symbols.join(", ")} · ${run.timeframe} · Run ${run.run_id}`
      );
      await refreshRuns(run.run_id);
      subscribeRunProgress(run.run_id);
    } catch (error) {
      setButtonState(runSubmitBtn, "启动回测", false);
      setStatusCard(runResult, String(error), "error");
      showBackfillAction(error.detail);
    }
  });

  refreshRunsBtn.addEventListener("click", async () => {
    setStatusCard(runResult, "正在刷新运行列表...");
    await refreshRuns(activeRunId);
    setStatusCard(runResult, "运行列表刷新完成。");
  });

  selectAllRunsBtn.addEventListener("click", () => {
    const checkboxes = Array.from(runsList.querySelectorAll('input[data-check]'));
    if (!checkboxes.length) {
      return;
    }
    const shouldSelectAll = checkboxes.some((item) => !item.checked);
    checkboxes.forEach((checkbox) => {
      checkbox.checked = shouldSelectAll;
      const runId = checkbox.dataset.check;
      if (!runId) {
        return;
      }
      if (shouldSelectAll) {
        checkedRuns.add(runId);
      } else {
        checkedRuns.delete(runId);
      }
    });
    updateSelectionActions();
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
    updateSelectionActions();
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
      setStatusCard(runResult, `正在对比 ${checkedRuns.size} 个运行结果...`);
      const payload = await request("/backtest/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_ids: Array.from(checkedRuns) }),
      });
      renderCompare(payload);
      setStatusCard(runResult, "报告对比已完成。");
    } catch (error) {
      compareShell.classList.remove("is-empty");
      compareEmpty.hidden = true;
      compareView.hidden = false;
      compareHeadline.className = "status-card status-card-error";
      compareHeadline.textContent = String(error);
      compareBars.innerHTML = "";
      compareTableBody.innerHTML = "";
      setStatusCard(runResult, String(error), "error");
    }
  });

  deleteRunsBtn.addEventListener("click", async () => {
    if (!checkedRuns.size) {
      setStatusCard(runResult, "请先勾选要删除的运行记录。", "error");
      return;
    }
    const runIds = Array.from(checkedRuns);
    setStatusCard(runResult, `正在删除 ${runIds.length} 个运行记录...`);
    let deleted = 0;
    for (const runId of runIds) {
      try {
        try {
          await request(`/backtest/runs/${runId}`, { method: "DELETE" });
        } catch (error) {
          if (String(error).includes("404")) {
            checkedRuns.delete(runId);
            runCache.delete(runId);
            deleted += 1;
            if (activeRunId === runId) {
              activeRunId = null;
              stopRunProgressStream();
            }
            continue;
          }
          if (!String(error).includes("405")) {
            throw error;
          }
          await request(`/backtest/runs/${runId}/delete`, { method: "POST" });
        }
        checkedRuns.delete(runId);
        runCache.delete(runId);
        deleted += 1;
        if (activeRunId === runId) {
          activeRunId = null;
          stopRunProgressStream();
        }
      } catch (_error) {
        // continue deleting remaining selected runs
      }
    }
    updateSelectionActions();
    await refreshRuns(activeRunId);
    if (deleted > 0) {
      setStatusCard(runResult, `已删除 ${deleted} 个运行记录。`);
    } else {
      setStatusCard(runResult, "删除失败，没有任何运行记录被删除。", "error");
    }
  });

  detectBacktestCapabilities().then(() =>
    Promise.all([loadStrategies(), loadExitProfiles()]).then(() => {
      restoreRunFormState();
      return refreshRuns();
    })
  );
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initDom);
} else {
  initDom();
}
