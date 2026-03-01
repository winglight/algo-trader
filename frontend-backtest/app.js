let apiBaseInput = null;
let pingBtn = null;
let pingResult = null;
let runForm = null;
let runResult = null;
let runsList = null;
let refreshRunsBtn = null;
let reportResult = null;
let eventsResult = null;
let compareBtn = null;
let compareResult = null;
let strategySelect = null;
let symbolsInput = null;
let timeframeInput = null;
let startTimeInput = null;
let endTimeInput = null;
let exitProfileSelect = null;
let exitParams = null;

const API_BASE_STORAGE_KEY = "backtest_console_api_base";
const checkedRuns = new Set();
const strategyIndex = new Map();
const strategyDetailCache = new Map();
let exitProfiles = [];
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

function print(target, payload) {
  target.textContent =
    typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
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

function resolveSymbols(parameters, definitions, strategy) {
  const result = [];
  const candidates = parseSymbolList(
    resolveParameterValue(parameters, definitions, ["symbols"])
  );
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
    wrapper.innerHTML = `
      ${param.label}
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

async function loadStrategies() {
  strategyIndex.clear();
  strategySelect.innerHTML = "";
  if (!backtestCapabilities.strategies) {
    const items = fallbackStrategies();
    populateStrategies(items);
    await applyStrategyDefaults();
    return;
  }
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "加载中...";
  strategySelect.appendChild(placeholder);
  try {
    const payload = await request("/backtest/strategies");
    const items = Array.isArray(payload.items) ? payload.items : [];
    populateStrategies(items.length ? items : fallbackStrategies());
    await applyStrategyDefaults();
  } catch (error) {
    populateStrategies(fallbackStrategies());
  }
}

async function loadExitProfiles() {
  if (backtestCapabilities.exitProfiles) {
    try {
      const payload = await request("/backtest/exit-profiles");
      exitProfiles = Array.isArray(payload.items) ? payload.items : [];
    } catch (error) {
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
      } catch (error) {
        print(runResult, String(error));
      }
    }
  }
  const parameters = detail?.strategy?.parameters || strategy.parameters || {};
  const definitions = Array.isArray(detail?.parameter_definitions)
    ? detail.parameter_definitions
    : [];
  const symbols = resolveSymbols(parameters, definitions, strategy);
  if (symbols.length) {
    symbolsInput.value = symbols.join(",");
  }
  const timeframe = resolveTimeframe(parameters, definitions);
  if (typeof timeframe === "string" && timeframe.trim()) {
    timeframeInput.value = timeframe.trim();
  }
}

function fallbackStrategies() {
  return [
    {
      name: "Mean Reversion",
      strategy_type: "mean_reversion",
      parameters: { symbol: "MNQ", interval: "5m" },
    },
    {
      name: "ORB FVG",
      strategy_type: "orb_fvg",
      parameters: { symbol: "MNQ", interval: "1m" },
    },
    {
      name: "BRR",
      strategy_type: "brr",
      parameters: { symbol: "MNQ", entry_timeframe: "5m" },
    },
    {
      name: "Momentum",
      strategy_type: "momentum",
      parameters: { symbol: "MNQ", interval: "5m" },
    },
    {
      name: "Dynamic ORB",
      strategy_type: "dynamic_orb_breakout",
      parameters: { symbol: "MNQ", interval: "5m" },
    },
    {
      name: "Buy The Dip",
      strategy_type: "buy_the_dip",
      parameters: { symbol: "MNQ", timeframe: "1h" },
    },
  ];
}

function fallbackExitProfiles() {
  return [
    {
      id: "fixed",
      name: "固定 RR",
      parameters: [
        { name: "rr_ratio", label: "RR Ratio", type: "number", default_value: 2 },
        {
          name: "risk_amount",
          label: "Risk Amount",
          type: "number",
          default_value: 100,
        },
      ],
    },
    {
      id: "atr",
      name: "ATR",
      parameters: [
        {
          name: "atr_period",
          label: "ATR Period",
          type: "number",
          default_value: 14,
        },
        {
          name: "atr_mult",
          label: "ATR Multiplier",
          type: "number",
          default_value: 2,
        },
      ],
    },
    {
      id: "trail_atr",
      name: "追踪 ATR",
      parameters: [
        {
          name: "atr_period",
          label: "ATR Period",
          type: "number",
          default_value: 14,
        },
        {
          name: "atr_mult",
          label: "ATR Multiplier",
          type: "number",
          default_value: 2,
        },
      ],
    },
  ];
}

function populateStrategies(items) {
  strategySelect.innerHTML = "";
  if (!items.length) {
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "未找到策略";
    strategySelect.appendChild(empty);
    return;
  }
  items.forEach((item, index) => {
    const value =
      item.id != null
        ? String(item.id)
        : item.strategy_type || item.name || `strategy-${index}`;
    strategyIndex.set(value, item);
    const option = document.createElement("option");
    option.value = value;
    option.textContent = item.name || item.strategy_type || value;
    strategySelect.appendChild(option);
  });
  strategySelect.value = strategySelect.options[0]?.value || "";
}

function setDefaultDates() {
  const now = new Date();
  const end = new Date(now);
  const start = new Date(now);
  start.setDate(start.getDate() - 30);
  const format = (value) => value.toISOString().slice(0, 16);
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
  } catch (error) {
    backtestCapabilities.strategies = false;
    backtestCapabilities.exitProfiles = false;
  }
}

async function refreshRuns() {
  try {
    const payload = await request("/backtest/runs");
    runsList.innerHTML = "";
    payload.items.forEach((run) => {
      const item = document.createElement("li");
      item.className = "run-item";
      const checked = checkedRuns.has(run.run_id) ? "checked" : "";
      item.innerHTML = `
        <div class="run-item-header">
          <input type="checkbox" data-check="${run.run_id}" ${checked} />
          <strong>${run.run_id}</strong>
        </div>
        <div class="run-item-meta">
          <span>${run.strategy_name}</span>
          <span>${(run.symbols || []).join(",")}</span>
          <span>${run.timeframe}</span>
          <span>${run.status}</span>
        </div>
        <div class="run-item-actions">
          <button data-report="${run.run_id}" type="button">报告</button>
          <button data-events="${run.run_id}" type="button">事件</button>
        </div>
      `;
      runsList.appendChild(item);
    });
  } catch (error) {
    print(runResult, String(error));
  }
}

async function showReport(runId) {
  try {
    const payload = await request(`/backtest/runs/${runId}/report`);
    print(reportResult, payload);
  } catch (error) {
    print(reportResult, String(error));
  }
}

async function showEvents(runId) {
  try {
    const payload = await request(`/backtest/runs/${runId}/events`);
    print(eventsResult, payload);
  } catch (error) {
    print(eventsResult, String(error));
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
  reportResult = document.querySelector("#reportResult");
  eventsResult = document.querySelector("#eventsResult");
  compareBtn = document.querySelector("#compareBtn");
  compareResult = document.querySelector("#compareResult");
  strategySelect = document.querySelector("#strategySelect");
  symbolsInput = document.querySelector("#symbolsInput");
  timeframeInput = document.querySelector("#timeframeInput");
  startTimeInput = document.querySelector("#startTimeInput");
  endTimeInput = document.querySelector("#endTimeInput");
  exitProfileSelect = document.querySelector("#exitProfileSelect");
  exitParams = document.querySelector("#exitParams");

  if (
    !apiBaseInput ||
    !pingBtn ||
    !pingResult ||
    !runForm ||
    !runResult ||
    !runsList ||
    !refreshRunsBtn ||
    !reportResult ||
    !eventsResult ||
    !compareBtn ||
    !compareResult ||
    !strategySelect ||
    !symbolsInput ||
    !timeframeInput ||
    !startTimeInput ||
    !endTimeInput ||
    !exitProfileSelect ||
    !exitParams
  ) {
    return;
  }

  apiBaseInput.value =
    localStorage.getItem(API_BASE_STORAGE_KEY) || apiBaseInput.value;

  pingBtn.addEventListener("click", async () => {
    try {
      const payload = await request("/healthz");
      print(pingResult, payload);
    } catch (error) {
      print(pingResult, String(error));
    }
  });

  strategySelect.addEventListener("change", () => {
    applyStrategyDefaults();
  });

  exitProfileSelect.addEventListener("change", () => {
    renderExitParams(exitProfileSelect.value);
  });

  runForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const selectedValue = strategySelect.value;
    const strategy = strategyIndex.get(selectedValue);
    const strategyName =
      (strategy && (strategy.name || strategy.strategy_type)) || "strategy";
    const strategyId = strategy && strategy.id != null ? Number(strategy.id) : null;
    const payload = {
      strategy_id: strategyId,
      strategy_name: strategyName,
      symbols: String(symbolsInput.value || "")
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean),
      timeframe: String(timeframeInput.value || "1m").trim(),
      start_time: toIso(startTimeInput.value),
      end_time: toIso(endTimeInput.value),
      exit_profile: String(exitProfileSelect.value || "").trim() || null,
      parameters: readExitParams(),
    };
    if (!payload.start_time || !payload.end_time) {
      print(runResult, "请先填写开始/结束时间。");
      return;
    }
    try {
      const created = await request("/backtest/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      print(runResult, created);
      await refreshRuns();
    } catch (error) {
      print(runResult, String(error));
    }
  });

  refreshRunsBtn.addEventListener("click", () => {
    refreshRuns();
  });

  runsList.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) {
      return;
    }
    if (target.dataset.report) {
      showReport(target.dataset.report);
      return;
    }
    if (target.dataset.events) {
      showEvents(target.dataset.events);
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
      print(compareResult, "请先在运行列表中勾选至少一个 run。");
      return;
    }
    try {
      const payload = await request("/backtest/compare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ run_ids: Array.from(checkedRuns) }),
      });
      print(compareResult, payload);
    } catch (error) {
      print(compareResult, String(error));
    }
  });

  setDefaultDates();
  detectBacktestCapabilities().then(() =>
    Promise.all([loadStrategies(), loadExitProfiles()]).then(() => refreshRuns())
  );
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initDom);
} else {
  initDom();
}
