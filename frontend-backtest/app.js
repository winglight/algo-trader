const apiBaseInput = document.querySelector("#apiBase");
const pingBtn = document.querySelector("#pingBtn");
const pingResult = document.querySelector("#pingResult");
const runForm = document.querySelector("#runForm");
const runResult = document.querySelector("#runResult");
const runsBody = document.querySelector("#runsBody");
const refreshRunsBtn = document.querySelector("#refreshRunsBtn");
const reportResult = document.querySelector("#reportResult");
const eventsResult = document.querySelector("#eventsResult");
const compareBtn = document.querySelector("#compareBtn");
const compareResult = document.querySelector("#compareResult");

const API_BASE_STORAGE_KEY = "backtest_console_api_base";
const checkedRuns = new Set();

apiBaseInput.value =
  localStorage.getItem(API_BASE_STORAGE_KEY) || apiBaseInput.value;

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

async function refreshRuns() {
  try {
    const payload = await request("/backtest/runs");
    runsBody.innerHTML = "";
    payload.items.forEach((run) => {
      const row = document.createElement("tr");
      const checked = checkedRuns.has(run.run_id) ? "checked" : "";
      row.innerHTML = `
        <td><input type="checkbox" data-check="${run.run_id}" ${checked} /></td>
        <td>${run.run_id}</td>
        <td>${run.strategy_name}</td>
        <td>${(run.symbols || []).join(",")}</td>
        <td>${run.status}</td>
        <td>
          <button data-report="${run.run_id}" type="button">报告</button>
          <button data-events="${run.run_id}" type="button">事件</button>
        </td>
      `;
      runsBody.appendChild(row);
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

pingBtn.addEventListener("click", async () => {
  try {
    const payload = await request("/healthz");
    print(pingResult, payload);
  } catch (error) {
    print(pingResult, String(error));
  }
});

runForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(runForm);
  const payload = {
    strategy_name: String(form.get("strategy_name") || "").trim(),
    symbols: String(form.get("symbols") || "")
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean),
    timeframe: String(form.get("timeframe") || "1m").trim(),
    bar_count: Number(form.get("bar_count") || 240),
    exit_profile: String(form.get("exit_profile") || "").trim() || null,
  };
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

runsBody.addEventListener("click", (event) => {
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

runsBody.addEventListener("change", (event) => {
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

refreshRuns();
