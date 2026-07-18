const TOKEN = window.__FREEAPI_TOKEN__ || "";
const state = { models: [], capabilities: [], accounts: [], usage: new Map(), history: [], images: [], logCursor: 0, logAbort: null, logsPaused: false, compatPlan: [], detailId: "", loginAccount: "", loginCreating: false, loginPoll: null, batchRunning: false, batchCancel: false, batchCurrentAccount: "" };
const $ = (id) => document.getElementById(id);
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  headers.set("Authorization", `Bearer ${TOKEN}`);
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers });
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : {}; } catch { data = { message: text }; }
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === "string" ? detail : detail?.message || data?.message || `HTTP ${response.status}`;
    const error = new Error(message);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}

let toastTimer;
function toast(message, error = false) {
  const el = $("toast");
  el.textContent = message;
  el.className = `toast show${error ? " error" : ""}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 3500);
}

function badge(value) {
  const v = String(value ?? "unknown");
  const good = ["ok", "ready", "running", "completed", "active", "healthy", "authenticated", "支持", "PASS"];
  const bad = ["failed", "error", "login_required", "site_changed", "timeout", "cancelled", "disabled", "不支持", "FAIL"];
  const waiting = ["queued", "stopped", "waiting_for_response", "streaming", "human_action_required", "rate_limited"];
  const cls = good.includes(v) ? "success" : bad.includes(v) ? "error" : waiting.includes(v) || v.startsWith("冷却") ? "warn" : "info";
  const span = document.createElement("span");
  span.className = `badge ${cls}`;
  span.textContent = v;
  return span;
}

function metric(label, value, note = "", cls = "") {
  const el = document.createElement("div");
  el.className = `metric ${cls}`;
  const l = document.createElement("div"); l.className = "metric-label"; l.textContent = label;
  const v = document.createElement("div"); v.className = "metric-value"; v.textContent = value;
  const n = document.createElement("div"); n.className = "metric-note"; n.textContent = note;
  el.append(l, v, n);
  return el;
}

function showPage(name) {
  document.querySelectorAll(".page").forEach((el) => el.classList.toggle("active", el.id === `page-${name}`));
  document.querySelectorAll(".nav-item").forEach((el) => el.classList.toggle("active", el.dataset.page === name));
  location.hash = name === "overview" ? "" : name;
  if (name === "accounts") loadAccounts(false);
  if (name === "requests") loadRequests();
  if (name === "models") renderModels();
  if (name === "stats") loadStats();
  if (name === "compat") prepareCompatSelectors();
  if (name === "exceptions") loadExceptions();
  if (name === "keys") loadKeys();
  if (name === "apiusage") renderApiUsage();
  if (name === "routing") loadRouting();
  if (name === "system") loadSystem();
  if (name === "logs") startLogStream(); else stopLogStream();
}

document.querySelectorAll(".nav-item").forEach((el) => el.addEventListener("click", () => showPage(el.dataset.page)));
document.querySelectorAll("[data-go]").forEach((el) => el.addEventListener("click", () => showPage(el.dataset.go)));

async function loadOverview() {
  try {
    const [overview, requests] = await Promise.all([api("/v1/dashboard/overview"), api("/v1/requests?limit=6")]);
    const stats = overview.stats;
    const metrics = $("overviewMetrics"); metrics.replaceChildren();
    metrics.append(
      metric("服务提供方", overview.provider_count, `共 ${overview.model_count} 个模型`, "accent"),
      metric("请求总数", stats.total_requests, `${stats.active} 个正在处理`),
      metric("成功率", `${stats.success_rate}%`, `${stats.completed} 成功 / ${stats.failed} 失败`, stats.failed ? "warn" : "success"),
      metric("平均耗时", `${stats.average_duration_s}s`, "从浏览器准备到完成"),
      metric("Devin 账号", overview.devin.account_count, `${overview.devin.available_count} 可调度 · ${overview.devin.strategy}`, overview.devin.disabled_count || overview.devin.cooling_count ? "warn" : ""),
      metric("活动告警", overview.open_alerts, "额度、登录与限速", overview.open_alerts ? "warn" : "success"),
      metric("当前队列", overview.queue_size, "所有浏览器 Worker 合计", overview.queue_size ? "warn" : "")
    );
    const providers = $("providerStatus"); providers.replaceChildren();
    Object.entries(overview.providers).forEach(([name, status]) => {
      const row = document.createElement("div"); row.className = "status-row";
      const main = document.createElement("div"); main.className = "status-main";
      const texts = document.createElement("div"); const title = document.createElement("b"); title.textContent = name;
      const small = document.createElement("small"); small.textContent = status.page ? `页面：${status.page}` : "浏览器尚未启动";
      texts.append(title, small); main.append(badge(status.browser), texts); row.append(main, badge(status.page || status.browser));
      if (name !== "devin") {
        const open = document.createElement("button");
        open.textContent = "打开浏览器登录";
        open.addEventListener("click", () => openProvider(name, open));
        row.append(open);
      }
      providers.append(row);
    });
    renderRequestRows($("recentOverview"), requests.data, true);
    $("serviceDot").className = "dot"; $("serviceText").textContent = `运行中 · v${overview.version}`;
  } catch (error) {
    $("serviceDot").className = "dot error"; $("serviceText").textContent = "连接失败";
    toast(error.message, true);
  }
}

function requestDuration(row) {
  if (!row.started_at) return "—";
  const end = row.finished_at || Date.now() / 1000;
  return `${Math.max(0, end - row.started_at).toFixed(1)}s`;
}

function formatTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

function renderRequestRows(container, rows, compact = false) {
  container.replaceChildren();
  if (!rows.length) {
    if (container.tagName === "TBODY") {
      const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "暂无请求"; tr.append(td); container.append(tr);
    } else {
      const empty = document.createElement("div"); empty.className = "empty"; empty.style.minHeight = "150px"; empty.textContent = "暂无请求"; container.append(empty);
    }
    return;
  }
  if (compact) {
    rows.forEach((row) => {
      const line = document.createElement("div"); line.className = "status-row";
      const main = document.createElement("div"); main.className = "status-main";
      const info = document.createElement("div"); const id = document.createElement("span"); id.className = "mono"; id.textContent = row.id.slice(0, 10);
      const sub = document.createElement("small"); sub.textContent = `${row.adapter} · ${formatTime(row.created_at)}`; info.append(id, sub); main.append(badge(row.state), info);
      const duration = document.createElement("span"); duration.className = "muted mono"; duration.textContent = requestDuration(row); line.append(main, duration); container.append(line);
      line.addEventListener("click", () => openRequestDetail(row.id));
    });
    return;
  }
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    const values = [formatTime(row.created_at), row.id.slice(0, 12), row.adapter];
    values.forEach((value, i) => { const td = document.createElement("td"); td.textContent = value; if (i === 1) td.className = "mono"; tr.append(td); });
    const status = document.createElement("td"); status.append(badge(row.state)); tr.append(status);
    const duration = document.createElement("td"); duration.className = "mono"; duration.textContent = requestDuration(row); tr.append(duration);
    const error = document.createElement("td"); error.className = row.error_kind ? "error-text" : "muted"; error.title = row.diagnostic || ""; error.textContent = row.error_kind ? `${row.error_kind}: ${row.diagnostic || ""}` : "—"; tr.append(error);
    tr.style.cursor = "pointer"; tr.addEventListener("click", () => openRequestDetail(row.id));
    container.append(tr);
  });
}

async function loadRequests() {
  const params = new URLSearchParams({ limit: "100" });
  if ($("requestState").value) params.set("state", $("requestState").value);
  if ($("requestAdapter").value.trim()) params.set("adapter", $("requestAdapter").value.trim());
  try { const data = await api(`/v1/requests?${params}`); renderRequestRows($("requestsTable"), data.data); }
  catch (error) { toast(error.message, true); }
}

async function downloadRequests(format) {
  const params = new URLSearchParams({ format, limit: "200" });
  if ($("requestState").value) params.set("state", $("requestState").value);
  if ($("requestAdapter").value.trim()) params.set("adapter", $("requestAdapter").value.trim());
  try {
    const response = await fetch(`/v1/requests/export?${params}`, { headers: { Authorization: `Bearer ${TOKEN}` } });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const url = URL.createObjectURL(await response.blob()); const link = document.createElement("a"); link.href = url; link.download = `freeapi-requests.${format}`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) { toast(error.message, true); }
}

async function openRequestDetail(id) {
  try {
    const detail = await api(`/v1/requests/${encodeURIComponent(id)}`);
    state.detailId = detail.id;
    $("detailId").textContent = detail.id;
    $("cancelDetail").hidden = !detail.can_cancel;
    $("retryDetail").hidden = !detail.can_retry;
    const summary = $("detailSummary"); summary.replaceChildren();
    [["适配器/账号", detail.adapter], ["状态", detail.state], ["创建时间", formatTime(detail.created_at)], ["耗时", requestDuration(detail)]].forEach(([label, value]) => {
      const cell = document.createElement("div"); const small = document.createElement("small"); small.textContent = label; const text = document.createElement("span"); text.textContent = value; cell.append(small, text); summary.append(cell);
    });
    const timeline = $("detailTimeline"); timeline.replaceChildren();
    (detail.events || []).forEach((event) => {
      const item = document.createElement("div"); item.className = "timeline-event";
      const name = document.createElement("b"); name.textContent = event.data?.state || event.event;
      const meta = document.createElement("span"); const extra = event.data?.error_kind ? ` · ${event.data.error_kind}` : ""; meta.textContent = `${formatTime(event.created_at)}${extra}`;
      item.append(name, meta); if (event.data?.diagnostic) { const diagnostic = document.createElement("span"); diagnostic.className = "error-text"; diagnostic.textContent = event.data.diagnostic; item.append(diagnostic); } timeline.append(item);
    });
    if (!detail.events?.length) { const empty = document.createElement("div"); empty.className = "muted"; empty.textContent = "旧请求没有持久化事件时间线"; timeline.append(empty); }
    $("detailDrawer").classList.add("open"); $("drawerBackdrop").classList.add("open");
  } catch (error) { toast(error.message, true); }
}

function closeRequestDetail() { $("detailDrawer").classList.remove("open"); $("drawerBackdrop").classList.remove("open"); }

async function cancelDetailRequest() {
  if (!state.detailId || !window.confirm("确定取消这个请求吗？")) return;
  try {
    await api(`/v1/jobs/${encodeURIComponent(state.detailId)}/cancel`, { method: "POST" });
    toast("取消请求已提交"); await openRequestDetail(state.detailId); await loadRequests();
  } catch (error) { toast(error.message, true); }
}

async function retryDetailRequest() {
  if (!state.detailId || !window.confirm("确定重新提交这个请求吗？这会再次调用网页模型并消耗额度。")) return;
  try {
    const result = await api(`/v1/requests/${encodeURIComponent(state.detailId)}/retry`, { method: "POST" });
    toast(`已重新提交：${result.id.slice(0, 12)}`); closeRequestDetail(); await loadRequests();
  } catch (error) { toast(error.message, true); }
}

async function copyDetailId() {
  if (!state.detailId) return;
  try { await navigator.clipboard.writeText(state.detailId); toast("请求 ID 已复制"); }
  catch { toast("浏览器未允许访问剪贴板", true); }
}

async function loadStats() {
  try {
    const data = await api(`/v1/stats?hours=${$("statsRange").value}`); const summary = data.summary;
    const metrics = $("statsMetrics"); metrics.replaceChildren(); metrics.append(
      metric("请求总数", summary.total_requests, `${data.hours} 小时范围`, "accent"),
      metric("成功率", `${summary.success_rate}%`, `${summary.completed} 成功 / ${summary.failed} 失败`, summary.failed ? "warn" : "success"),
      metric("P50 延迟", `${data.p50_duration_s}s`, "中位请求耗时"),
      metric("P95 延迟", `${data.p95_duration_s}s`, "慢请求分位数")
    );
    const chart = $("statsChart"); chart.replaceChildren(); const max = Math.max(1, ...data.series.map((row) => row.requests));
    if (!data.series.length) { const empty = document.createElement("div"); empty.className = "empty compact"; empty.textContent = "选定时间范围内暂无请求"; chart.append(empty); }
    data.series.forEach((row) => {
      const column = document.createElement("div"); column.className = "bar-column"; column.title = `${new Date(row.bucket * 1000).toLocaleString("zh-CN")}\n请求 ${row.requests} · 成功 ${row.completed} · 失败 ${row.failed}`;
      const stack = document.createElement("div"); stack.className = "bar-stack"; stack.style.height = `${Math.max(4, row.requests / max * 220)}px`;
      const ok = document.createElement("div"); ok.className = "bar-ok"; ok.style.height = `${row.completed / row.requests * 100}%`;
      const fail = document.createElement("div"); fail.className = "bar-fail"; fail.style.height = `${row.failed / row.requests * 100}%`;
      const label = document.createElement("span"); label.className = "bar-label"; const date = new Date(row.bucket * 1000); label.textContent = data.hours > 48 ? `${date.getMonth() + 1}/${date.getDate()}` : `${String(date.getHours()).padStart(2, "0")}:00`;
      stack.append(ok, fail); column.append(stack, label); chart.append(column);
    });
    const tbody = $("adapterStats"); tbody.replaceChildren(); summary.by_adapter.forEach((row) => {
      const tr = document.createElement("tr"); const rate = row.requests ? `${(row.completed * 100 / row.requests).toFixed(1)}%` : "0%";
      [row.adapter_id, row.requests, row.completed, rate].forEach((value, index) => { const td = document.createElement("td"); td.textContent = value; if (index === 0) td.className = "mono"; tr.append(td); }); tbody.append(tr);
    });
  } catch (error) { toast(error.message, true); }
}

function normalizeUsage(data) {
  const rows = data?.object === "list" ? data.data || [] : data ? [data] : [];
  state.usage.clear(); rows.forEach((item) => state.usage.set(item.account || "default", item));
}

async function loadAccounts(refreshUsage = false) {
  try {
    const calls = [api("/v1/providers/devin/accounts"), api("/v1/browser/status")];
    if (refreshUsage) calls.push(api("/v1/providers/devin/usage"));
    const [accounts, browserStatus, usage] = await Promise.all(calls);
    state.accounts = accounts.data || [];
    state.accounts.forEach((account) => { if (account.usage) state.usage.set(account.id, account.usage); });
    if (usage) normalizeUsage(usage);
    $("poolStrategy").value = accounts.strategy;
    $("balanceThreshold").value = accounts.low_balance_threshold ?? 0;
    $("usagePollInterval").value = String(accounts.usage_poll_interval_s ?? 300);
    const statuses = browserStatus.devin_accounts || (state.accounts.length === 1 ? { [state.accounts[0].id]: browserStatus } : {});
    const tbody = $("accountsTable"); tbody.replaceChildren();
    let running = 0; let balance = 0; let balanceKnown = 0; let unavailable = 0;
    state.accounts.forEach((account) => {
      const pageStatus = statuses[account.id]?.page || null;
      const browser = statuses[account.id]?.browser || account.browser;
      const usageRow = state.usage.get(account.id);
      const health = account.health || { enabled: true, cooling_down: false, cooldown_remaining_s: 0 };
      if (browser === "running") running += 1;
      if (!health.enabled || health.cooling_down || health.quota_blocked) unavailable += 1;
      if (typeof usageRow?.remaining_balance === "number") { balance += usageRow.remaining_balance; balanceKnown += 1; }
      const tr = document.createElement("tr");
      const name = document.createElement("td"); name.className = "mono"; name.textContent = account.id; tr.append(name);
      const healthCell = document.createElement("td"); healthCell.append(badge(!health.enabled ? "disabled" : health.quota_blocked ? "余额不足" : health.cooling_down ? `冷却 ${Math.ceil(health.cooldown_remaining_s)}s` : "healthy")); tr.append(healthCell);
      const b = document.createElement("td"); b.append(badge(browser)); tr.append(b);
      const p = document.createElement("td"); p.append(badge(pageStatus || "unknown")); tr.append(p);
      const loginCell = document.createElement("td"); loginCell.append(badge(account.login?.phase || "idle")); tr.append(loginCell);
      const plan = document.createElement("td"); plan.textContent = usageRow?.plan || (usageRow?.error_kind ? "读取失败" : "—"); tr.append(plan);
      const money = document.createElement("td"); money.className = "mono"; money.textContent = typeof usageRow?.remaining_balance === "number" ? `$${usageRow.remaining_balance.toFixed(2)}` : "—"; tr.append(money);
      const queue = document.createElement("td"); queue.textContent = account.queue_size; tr.append(queue);
      const action = document.createElement("td"); action.className = "table-actions";
      const refreshBalance = document.createElement("button"); refreshBalance.textContent = "刷新额度"; refreshBalance.addEventListener("click", () => refreshAccountUsage(account.id, refreshBalance));
      const login = document.createElement("button"); login.textContent = "辅助登录"; login.addEventListener("click", () => openLoginDialog(account.id));
      const open = document.createElement("button"); open.textContent = browser === "running" ? "查看/登录" : "打开浏览器"; open.addEventListener("click", () => openAccount(account.id, open));
      const toggle = document.createElement("button"); toggle.textContent = health.enabled ? "停用" : "启用"; toggle.addEventListener("click", () => updateAccountHealth(account.id, { enabled: !health.enabled }));
      const stop = document.createElement("button"); stop.textContent = "停止浏览器"; stop.disabled = browser !== "running"; stop.addEventListener("click", () => stopAccount(account.id));
      const remove = document.createElement("button"); remove.textContent = "移除"; remove.addEventListener("click", () => removeAccount(account.id));
      action.append(refreshBalance, login, open, toggle, stop, remove);
      if (health.cooling_down) { const clear = document.createElement("button"); clear.textContent = "解除冷却"; clear.addEventListener("click", () => updateAccountHealth(account.id, { clear_cooldown: true })); action.append(clear); }
      tr.append(action);
      tbody.append(tr);
    });
    const summary = $("accountSummary"); summary.replaceChildren(); summary.append(
      metric("账号总数", state.accounts.length, `策略：${accounts.strategy}`, "accent"),
      metric("浏览器运行中", running, `${state.accounts.length - running} 个已停止`, running ? "success" : "warn"),
      metric("暂不可调度", unavailable, "停用、冷却或低余额账号", unavailable ? "warn" : "success"),
      metric("已读取余额", balanceKnown ? `$${balance.toFixed(2)}` : "—", `${balanceKnown}/${state.accounts.length} 个账号`),
      metric("排队请求", state.accounts.reduce((sum, a) => sum + a.queue_size, 0), "所有 Devin 账号合计")
    );
    fillAccountSelect();
    prepareCompatSelectors();
    loadUsageHistory();
  } catch (error) {
    if (error.status === 404) {
      $("accountsTable").replaceChildren();
      $("accountSummary").replaceChildren(metric("Devin", "未启用", "启动服务时加入 devin 适配器", "warn"));
    } else toast(error.message, true);
  }
}

async function loadUsageHistory() {
  try {
    const data = await api("/v1/providers/devin/usage/history?hours=24");
    const grouped = new Map();
    (data.data || []).forEach((row) => { if (!grouped.has(row.account)) grouped.set(row.account, []); grouped.get(row.account).push(row); });
    const tbody = $("usageHistoryTable"); tbody.replaceChildren();
    if (!grouped.size) { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "暂无额度样本；点击“刷新额度”或等待自动检查"; tr.append(td); tbody.append(tr); return; }
    grouped.forEach((rows, account) => {
      const balances = rows.filter((row) => typeof row.remaining_balance === "number"); const first = balances[0]; const last = balances[balances.length - 1]; const change = first && last ? last.remaining_balance - first.remaining_balance : null;
      const values = [account, first ? `$${first.remaining_balance.toFixed(2)}` : "—", last ? `$${last.remaining_balance.toFixed(2)}` : "—", change == null ? "—" : `${change >= 0 ? "+" : ""}$${change.toFixed(2)}`, formatTime(rows[rows.length - 1].created_at), rows.length];
      const tr = document.createElement("tr"); values.forEach((value, index) => { const td = document.createElement("td"); td.textContent = value; if ([0, 1, 2, 3].includes(index)) td.className = "mono"; if (index === 3 && change != null) td.style.color = change < 0 ? "var(--warn)" : "var(--success)"; tr.append(td); }); tbody.append(tr);
    });
  } catch (error) { if (error.status !== 404) toast(error.message, true); }
}

async function refreshAccountUsage(account, button) {
  button.disabled = true;
  const original = button.textContent;
  button.textContent = "刷新中…";
  try {
    const usage = await api("/v1/providers/devin/usage", { headers: { "X-FreeAPI-Account": account } });
    state.usage.set(account, usage);
    const balance = typeof usage.remaining_balance === "number" ? `$${usage.remaining_balance.toFixed(2)}` : "读取完成";
    toast(`${account} 额度已刷新：${balance}`);
  } catch (error) {
    toast(`${account} 额度刷新失败：${error.message}`, true);
  } finally {
    button.textContent = original;
    await loadAccounts(false);
  }
}

async function openAccount(account, button) {
  button.disabled = true; button.textContent = "正在打开…";
  try { const result = await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}/open`, { method: "POST" }); toast(`${account} 浏览器已打开，页面状态：${result.page}`); await loadAccounts(false); }
  catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
}

async function openProvider(name, button) {
  button.disabled = true; button.textContent = "正在打开…";
  try {
    const result = await api(`/v1/providers/${encodeURIComponent(name)}/open`, { method: "POST" });
    toast(`${name} 浏览器已打开，页面状态：${result.page}`);
    await loadOverview();
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    button.textContent = "打开浏览器登录";
  }
}

function stopLoginPolling() {
  if (state.loginPoll) clearTimeout(state.loginPoll);
  state.loginPoll = null;
}

function renderLoginStatus(data) {
  const target = $("loginStatusCard"); target.replaceChildren();
  const top = document.createElement("div"); top.className = "login-status-top";
  const title = document.createElement("b"); title.textContent = "当前状态";
  const phase = badge(data.phase || "idle"); top.append(title, phase);
  const message = document.createElement("div"); message.className = "login-status-message"; message.textContent = data.message || "尚未启动辅助登录";
  const meta = document.createElement("div"); meta.className = "login-status-meta";
  const saved = data.credentials?.saved ? `已保存凭据：${data.credentials.username_hint || "已配置"}` : "未保存凭据";
  const storage = data.credentials?.persistent_supported ? "Windows DPAPI 可用" : "当前平台仅支持一次性凭据";
  meta.textContent = `${saved} · ${storage}${data.updated_at ? ` · 更新于 ${formatTime(data.updated_at)}` : ""}`;
  target.append(top, message, meta);
  $("cancelAssistedLogin").disabled = state.loginCreating || !data.running;
  $("startAssistedLogin").disabled = Boolean(data.running);
  $("openLoginBrowser").disabled = Boolean(data.running);
  $("deleteLoginCredentials").disabled = state.loginCreating || !data.credentials?.saved;
  $("rememberLoginCredentials").disabled = !data.credentials?.persistent_supported;
  if (data.credentials?.saved && !$("loginUsername").value) $("loginUsername").placeholder = `留空使用 ${data.credentials.username_hint}`;
}

async function refreshLoginStatus(schedule = true) {
  if (!state.loginAccount || !$("loginDialog").open) return;
  try {
    const data = await api(`/v1/providers/devin/accounts/${encodeURIComponent(state.loginAccount)}/login`);
    renderLoginStatus(data);
    if (schedule && data.running) {
      stopLoginPolling();
      state.loginPoll = setTimeout(() => refreshLoginStatus(true), 1200);
    } else if (!data.running) {
      stopLoginPolling();
      await loadAccounts(false);
    }
  } catch (error) { stopLoginPolling(); toast(error.message, true); }
}

async function openLoginDialog(account) {
  state.loginCreating = false;
  state.loginAccount = account;
  $("loginDialogTitle").textContent = "Devin 辅助登录";
  $("loginDialogAccount").textContent = account;
  $("loginUsername").value = "";
  $("loginPassword").value = "";
  $("loginUsername").placeholder = "留空可使用已保存凭据或完全手动登录";
  $("rememberLoginCredentials").checked = false;
  if (!$("loginDialog").open) $("loginDialog").showModal();
  await refreshLoginStatus(true);
}

function openNewAccountDialog() {
  stopLoginPolling();
  state.loginCreating = true;
  state.loginAccount = "";
  $("loginDialogTitle").textContent = "添加 Devin 账号";
  $("loginDialogAccount").textContent = "登录后自动加入账号池";
  $("loginUsername").value = "";
  $("loginUsername").placeholder = "必填；邮箱 @ 前的部分将作为账号 ID";
  $("loginPassword").value = "";
  $("rememberLoginCredentials").checked = false;
  const persistent = state.accounts[0]?.login?.credentials?.persistent_supported ?? false;
  renderLoginStatus({ phase: "idle", message: "填写 Devin 邮箱和密码后可直接登录，或打开浏览器手动完成登录", running: false, credentials: { saved: false, persistent_supported: persistent } });
  if (!$("loginDialog").open) $("loginDialog").showModal();
  $("loginUsername").focus();
}

function closeLoginDialog() {
  stopLoginPolling();
  state.loginCreating = false;
  state.loginAccount = "";
  $("loginPassword").value = "";
  if ($("loginDialog").open) $("loginDialog").close();
}

async function startAssistedLogin() {
  const creating = state.loginCreating;
  const account = state.loginAccount;
  if (!creating && !account) return;
  const username = $("loginUsername").value.trim();
  const password = $("loginPassword").value;
  if (creating && !username) { renderLoginStatus({ phase: "failed", message: "添加账号必须填写 Devin 登录邮箱。", running: false, credentials: { saved: false, persistent_supported: !$("rememberLoginCredentials").disabled } }); $("loginUsername").focus(); return; }
  if (creating && !password) { renderLoginStatus({ phase: "failed", message: "添加账号必须填写 Devin 密码；也可以选择打开浏览器手动登录。", running: false, credentials: { saved: false, persistent_supported: !$("rememberLoginCredentials").disabled } }); $("loginPassword").focus(); return; }
  const body = { remember: $("rememberLoginCredentials").checked, timeout_s: 300 };
  if (username) body.username = username;
  if (password) body.password = password;
  $("startAssistedLogin").disabled = true;
  try {
    const endpoint = creating ? "/v1/providers/devin/accounts/onboard" : `/v1/providers/devin/accounts/${encodeURIComponent(account)}/login`;
    const data = await api(endpoint, { method: "POST", body: JSON.stringify(body) });
    if (creating) {
      state.loginCreating = false;
      state.loginAccount = data.account;
      $("loginDialogTitle").textContent = "Devin 辅助登录";
      $("loginDialogAccount").textContent = data.account;
      $("loginUsername").placeholder = "留空可使用已保存凭据或完全手动登录";
    }
    $("loginPassword").value = "";
    renderLoginStatus(data); toast(creating ? `${data.account} 已创建并启动辅助登录` : `${data.account} 辅助登录已启动`); await loadAccounts(false); await refreshLoginStatus(true);
  } catch (error) {
    $("startAssistedLogin").disabled = false;
    let current = { phase: "failed", running: false, credentials: { saved: false, persistent_supported: true } };
    if (!creating) { try { current = await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}/login`); } catch {} }
    if (!creating && current.running) {
      renderLoginStatus(current);
      toast(`${account} 已有辅助登录任务正在运行`);
      await refreshLoginStatus(true);
    } else {
      renderLoginStatus({ ...current, phase: "failed", running: false, message: `登录启动失败：${error.message}` });
      toast(error.message, true);
    }
  }
}

async function cancelAssistedLogin() {
  if (!state.loginAccount) return;
  try {
    const data = await api(`/v1/providers/devin/accounts/${encodeURIComponent(state.loginAccount)}/login/cancel`, { method: "POST" });
    renderLoginStatus(data); await refreshLoginStatus(true);
  } catch (error) { toast(error.message, true); }
}

async function deleteLoginCredentials() {
  if (!state.loginAccount || !window.confirm(`删除 ${state.loginAccount} 已加密保存的 Devin 凭据？浏览器 Profile 和现有 Cookie 不受影响。`)) return;
  try {
    await api(`/v1/providers/devin/accounts/${encodeURIComponent(state.loginAccount)}/credentials`, { method: "DELETE" });
    toast("已保存凭据已删除"); await refreshLoginStatus(false);
  } catch (error) { toast(error.message, true); }
}

async function openLoginBrowser() {
  const creating = state.loginCreating;
  if (!creating && !state.loginAccount) return;
  const button = $("openLoginBrowser"); button.disabled = true;
  const original = button.textContent; button.textContent = "正在打开…";
  try {
    let account = state.loginAccount;
    if (creating) {
      const username = $("loginUsername").value.trim();
      if (!username) { toast("请先填写 Devin 登录邮箱以生成账号 ID", true); $("loginUsername").focus(); return; }
      const created = await api("/v1/providers/devin/accounts", { method: "POST", body: JSON.stringify({ username }) });
      account = created.id;
      state.loginCreating = false;
      state.loginAccount = account;
      $("loginDialogTitle").textContent = "Devin 手动登录";
      $("loginDialogAccount").textContent = account;
      $("loginUsername").placeholder = "留空可使用已保存凭据或完全手动登录";
    }
    const result = await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}/open`, { method: "POST" });
    toast(`${account} 浏览器已打开，请在窗口中手动完成登录，页面状态：${result.page}`);
    await loadAccounts(false);
    if (state.loginAccount) await refreshLoginStatus(true);
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; button.textContent = original; }
}

async function addAccount() {
  openNewAccountDialog();
}

function maskBatchEmail(email) {
  const [local, domain] = email.split("@", 2);
  return `${local.slice(0, 1)}***@${domain}`;
}

function parseBatchAccounts(raw) {
  const entries = [];
  const errors = [];
  const seen = new Set();
  raw.split(/\r?\n/).forEach((source, index) => {
    const line = source.trim();
    if (!line) return;
    const separator = line.indexOf("----");
    const email = separator >= 0 ? line.slice(0, separator).trim() : "";
    const password = separator >= 0 ? line.slice(separator + 4).trim() : "";
    const key = email.toLowerCase();
    if (separator < 0) errors.push(`第 ${index + 1} 行缺少 ---- 分隔符`);
    else if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email) || email.length > 254) errors.push(`第 ${index + 1} 行邮箱格式无效`);
    else if (!password || password.length > 1024) errors.push(`第 ${index + 1} 行密码为空或过长`);
    else if (seen.has(key)) errors.push(`第 ${index + 1} 行邮箱重复`);
    else { seen.add(key); entries.push({ line: index + 1, email, password }); }
  });
  if (entries.length > 100) errors.push("单次最多添加 100 个账号");
  if (!entries.length && !errors.length) errors.push("请至少输入一个账号");
  return { entries, errors };
}

function renderBatchResult(entry, phase, message = "") {
  let row = $(`batchAccountResult${entry.line}`);
  if (!row) {
    row = document.createElement("div"); row.id = `batchAccountResult${entry.line}`; row.className = "batch-account-result";
    const line = document.createElement("span"); line.textContent = `#${entry.line}`;
    const email = document.createElement("span"); email.className = "mono"; email.textContent = maskBatchEmail(entry.email);
    const status = document.createElement("span"); status.className = "batch-result-phase";
    const detail = document.createElement("span"); detail.className = "batch-result-message muted";
    row.append(line, email, status, detail); $("batchAccountResults").append(row);
  }
  const phaseTarget = row.querySelector(".batch-result-phase"); phaseTarget.replaceChildren(badge(phase));
  row.querySelector(".batch-result-message").textContent = message;
}

function openBatchAccountDialog() {
  if (state.batchRunning) return;
  $("batchAccountInput").value = "";
  $("rememberBatchCredentials").checked = false;
  $("batchAccountResults").replaceChildren();
  $("batchAccountSummary").textContent = "尚未开始";
  $("batchAccountDialog").showModal();
  $("batchAccountInput").focus();
}

function closeBatchAccountDialog() {
  if (state.batchRunning) { toast("请先停止批量任务", true); return; }
  $("batchAccountInput").value = "";
  $("batchAccountResults").replaceChildren();
  if ($("batchAccountDialog").open) $("batchAccountDialog").close();
}

async function startBatchAccounts() {
  if (state.batchRunning) return;
  const { entries, errors } = parseBatchAccounts($("batchAccountInput").value);
  if (errors.length) {
    $("batchAccountSummary").textContent = errors.slice(0, 8).join("；");
    return;
  }
  const remember = $("rememberBatchCredentials").checked;
  $("batchAccountInput").value = "";
  $("batchAccountResults").replaceChildren();
  state.batchRunning = true; state.batchCancel = false; state.batchCurrentAccount = "";
  $("startBatchAccounts").disabled = true; $("cancelBatchAccounts").disabled = false; $("closeBatchAccounts").disabled = true;
  let completed = 0; let failed = 0;
  try {
    for (const entry of entries) {
      if (state.batchCancel) break;
      renderBatchResult(entry, "queued", "正在创建账号");
      try {
        const started = await api("/v1/providers/devin/accounts/onboard", {
          method: "POST",
          body: JSON.stringify({ username: entry.email, password: entry.password, remember, timeout_s: 300 }),
        });
        entry.password = "";
        state.batchCurrentAccount = started.account;
        renderBatchResult(entry, "running", `${started.account} · 正在登录`);
        let status = started;
        while (!state.batchCancel && status.running) {
          await delay(1200);
          status = await api(`/v1/providers/devin/accounts/${encodeURIComponent(started.account)}/login`);
          renderBatchResult(entry, status.phase || "running", `${started.account} · ${status.message || "正在登录"}`);
        }
        if (state.batchCancel) {
          try { await api(`/v1/providers/devin/accounts/${encodeURIComponent(started.account)}/login/cancel`, { method: "POST" }); } catch {}
          renderBatchResult(entry, "cancelled", `${started.account} · 批量任务已停止`);
          break;
        }
        if (status.phase === "authenticated") {
          completed += 1; renderBatchResult(entry, "authenticated", `${started.account} · 登录成功`);
        } else {
          failed += 1; renderBatchResult(entry, "failed", `${started.account} · ${status.message || status.phase || "登录失败"}`);
        }
      } catch (error) {
        entry.password = "";
        failed += 1; renderBatchResult(entry, "failed", error.message);
      } finally {
        entry.password = "";
        state.batchCurrentAccount = "";
      }
      $("batchAccountSummary").textContent = `共 ${entries.length} 个 · 成功 ${completed} · 失败 ${failed} · 剩余 ${entries.length - completed - failed}`;
      await loadAccounts(false);
    }
  } finally {
    entries.forEach((entry) => { entry.password = ""; });
    state.batchRunning = false; state.batchCurrentAccount = "";
    $("startBatchAccounts").disabled = false; $("cancelBatchAccounts").disabled = true; $("closeBatchAccounts").disabled = false;
    const stopped = state.batchCancel ? " · 已停止" : "";
    $("batchAccountSummary").textContent = `共 ${entries.length} 个 · 成功 ${completed} · 失败 ${failed}${stopped}`;
    await loadAccounts(false);
  }
}

async function cancelBatchAccounts() {
  if (!state.batchRunning) return;
  state.batchCancel = true;
  $("cancelBatchAccounts").disabled = true;
  $("batchAccountSummary").textContent = "正在停止当前登录任务…";
  if (state.batchCurrentAccount) {
    try { await api(`/v1/providers/devin/accounts/${encodeURIComponent(state.batchCurrentAccount)}/login/cancel`, { method: "POST" }); } catch {}
  }
}

async function stopAccount(account) {
  try { await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}/stop`, { method: "POST" }); toast(`${account} 浏览器已停止`); await loadAccounts(false); }
  catch (error) { toast(error.message, true); }
}

async function removeAccount(account) {
  if (!window.confirm(`移除账号 ${account}？浏览器 Profile 和登录数据会保留在磁盘，可稍后重新添加。`)) return;
  try { await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}`, { method: "DELETE" }); toast(`${account} 已从账号池移除，Profile 已保留`); await loadAccounts(false); }
  catch (error) { toast(error.message, true); }
}

async function updateAccountHealth(account, change) {
  try {
    await api(`/v1/providers/devin/accounts/${encodeURIComponent(account)}`, { method: "PATCH", body: JSON.stringify(change) });
    toast(`${account} 状态已更新`);
    await Promise.all([loadAccounts(false), loadOverview()]);
    if ($("page-exceptions").classList.contains("active")) loadExceptions();
  } catch (error) { toast(error.message, true); }
}

async function updatePoolConfig() {
  const body = { strategy: $("poolStrategy").value, low_balance_threshold: Number($("balanceThreshold").value || 0), usage_poll_interval_s: Number($("usagePollInterval").value || 0) };
  try { await api("/v1/providers/devin/pool/config", { method: "PUT", body: JSON.stringify(body) }); toast("账号池配置已保存"); await Promise.all([loadAccounts(false), loadOverview()]); }
  catch (error) { toast(error.message, true); }
}

async function loadModels() {
  try {
    const [models, capabilities] = await Promise.all([api("/v1/models"), api("/v1/model-capabilities")]);
    state.models = models.data || []; state.capabilities = capabilities.data || [];
    const select = $("modelSelect"); select.replaceChildren();
    state.models.forEach((model) => { const option = document.createElement("option"); option.value = model.id; option.textContent = `${model.id} · ${model.owned_by.replace("freeapi/", "")}`; select.append(option); });
    updateAccountVisibility(); renderModels(); prepareCompatSelectors();
  } catch (error) { toast(error.message, true); }
}

function renderModels() {
  const query = ($("modelSearch").value || "").trim().toLowerCase();
  const tbody = $("modelsTable"); tbody.replaceChildren();
  state.capabilities.filter((m) => !query || m.id.toLowerCase().includes(query) || m.provider.includes(query)).forEach((m) => {
    const tr = document.createElement("tr");
    const name = document.createElement("td"); name.className = "mono"; name.textContent = m.id; tr.append(name);
    const provider = document.createElement("td"); provider.append(badge(m.provider)); tr.append(provider);
    [m.streaming, m.images, m.reasoning].forEach((value) => { const td = document.createElement("td"); td.append(badge(value ? "支持" : "不支持")); tr.append(td); });
    [m.structured_output, m.tools].forEach((value) => { const td = document.createElement("td"); td.append(badge(value === "prompt_emulated" ? "提示词模拟" : value)); tr.append(td); });
    tbody.append(tr);
  });
}

function fillAccountSelect() {
  const select = $("accountSelect"); const current = select.value; select.replaceChildren();
  const auto = document.createElement("option"); auto.value = ""; auto.textContent = "自动选择"; select.append(auto);
  state.accounts.forEach((account) => { const option = document.createElement("option"); option.value = account.id; option.textContent = account.id; select.append(option); });
  if ([...select.options].some((o) => o.value === current)) select.value = current;
}

function updateAccountVisibility() {
  const model = state.models.find((m) => m.id === $("modelSelect").value);
  $("accountField").style.display = model?.owned_by === "freeapi/devin" ? "flex" : "none";
}

function addMessage(role, text = "") {
  const messages = $("messages"); const empty = messages.querySelector(".empty"); if (empty) empty.remove();
  const wrapper = document.createElement("div"); wrapper.className = `message ${role}`;
  const bubble = document.createElement("div"); bubble.className = "bubble";
  const label = document.createElement("div"); label.className = "message-role"; label.textContent = role === "user" ? "用户" : "助手";
  const reasoning = document.createElement("div"); reasoning.className = "reasoning"; reasoning.hidden = true;
  const content = document.createElement("div"); content.className = "md"; if (role === "user") content.textContent = text; else content.innerHTML = renderMarkdown(text);
  bubble.append(label, reasoning, content); wrapper.append(bubble); messages.append(wrapper); messages.scrollTop = messages.scrollHeight;
  return { wrapper, content, reasoning };
}

function setReasoning(target, text) { target.hidden = !text; target.textContent = text ? `思考\n${text}` : ""; }

function escapeHtml(text) {
  return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function renderInline(text) {
  const codes = [];
  let out = text.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
  out = out
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/__([^_]+)__/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*(?!\s)([^*]+?)\*/g, "$1<em>$2</em>")
    .replace(/~~([^~]+)~~/g, "<del>$1</del>")
    .replace(/\[([^\]]+)\]\((https?:[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return out.replace(/\u0000(\d+)\u0000/g, (_, n) => `<code>${codes[n]}</code>`);
}

const _MD_SPECIAL = /^(#{1,6}\s+|```|\s*[-*+]\s+|\s*\d+\.\s+|&gt;\s?|\s*(-{3,}|\*{3,}|_{3,})\s*$)/;

function renderMarkdown(src) {
  const lines = escapeHtml(src).split("\n");
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(/^```(\w*)\s*$/);
    if (fence) {
      const code = []; i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) { code.push(lines[i]); i++; }
      i++;
      blocks.push(`<pre><code>${code.join("\n")}</code></pre>`); continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) { const lvl = heading[1].length; blocks.push(`<h${lvl}>${renderInline(heading[2])}</h${lvl}>`); i++; continue; }
    if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) { blocks.push("<hr>"); i++; continue; }
    if (/^&gt;\s?/.test(line)) {
      const quote = [];
      while (i < lines.length && /^&gt;\s?/.test(lines[i])) { quote.push(lines[i].replace(/^&gt;\s?/, "")); i++; }
      blocks.push(`<blockquote>${renderInline(quote.join("<br>"))}</blockquote>`); continue;
    }
    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) { items.push(`<li>${renderInline(lines[i].replace(/^\s*[-*+]\s+/, ""))}</li>`); i++; }
      blocks.push(`<ul>${items.join("")}</ul>`); continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) { items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`); i++; }
      blocks.push(`<ol>${items.join("")}</ol>`); continue;
    }
    if (/^\s*$/.test(line)) { i++; continue; }
    const para = [];
    while (i < lines.length && !/^\s*$/.test(lines[i]) && !_MD_SPECIAL.test(lines[i])) { para.push(lines[i]); i++; }
    blocks.push(`<p>${renderInline(para.join("<br>"))}</p>`);
  }
  return blocks.join("");
}

function setMarkdown(target, text) { target.content.innerHTML = renderMarkdown(text); }

async function filesToDataUrls(files) {
  return Promise.all([...files].slice(0, 8).map((file) => new Promise((resolve, reject) => {
    const reader = new FileReader(); reader.onload = () => resolve({ name: file.name, url: reader.result }); reader.onerror = reject; reader.readAsDataURL(file);
  })));
}

function renderImages() {
  const preview = $("imagePreview"); preview.replaceChildren();
  state.images.forEach((image, index) => { const img = document.createElement("img"); img.src = image.url; img.title = `${image.name}（点击移除）`; img.addEventListener("click", () => { state.images.splice(index, 1); renderImages(); }); preview.append(img); });
}

async function addImages(files) {
  const incoming = [...files].filter((file) => file && file.type.startsWith("image/"));
  if (!incoming.length) return 0;
  const room = Math.max(0, 8 - state.images.length);
  if (!room) { toast("最多添加 8 张图片", true); return 0; }
  const added = await filesToDataUrls(incoming.slice(0, room));
  state.images.push(...added); renderImages();
  return added.length;
}

async function sendChat() {
  const input = $("promptInput"); const text = input.value.trim(); if (!text && !state.images.length) return;
  const button = $("sendButton"); button.disabled = true; input.disabled = true; input.value = "";
  addMessage("user", text || "请分析图片"); const target = addMessage("assistant");
  const started = performance.now(); let answer = "", reasoning = "";
  const content = state.images.length ? [{ type: "text", text: text || "请分析图片" }, ...state.images.map((img) => ({ type: "image_url", image_url: { url: img.url } }))] : text;
  const messages = [...state.history];
  const system = $("systemPrompt").value.trim(); if (system) messages.unshift({ role: "system", content: system });
  messages.push({ role: "user", content });
  const body = { model: $("modelSelect").value, messages, stream: $("streamToggle").checked, enable_thinking: $("thinkingToggle").checked };
  if ($("jsonToggle").checked) body.response_format = { type: "json_object" };
  const headers = new Headers({ "Content-Type": "application/json", Authorization: `Bearer ${TOKEN}` });
  if ($("accountField").style.display !== "none" && $("accountSelect").value) headers.set("X-FreeAPI-Account", $("accountSelect").value);
  try {
    const response = await fetch("/v1/chat/completions", { method: "POST", headers, body: JSON.stringify(body) });
    if (!response.ok) { const err = await response.json().catch(() => ({})); throw new Error(err.detail?.message || err.detail || `HTTP ${response.status}`); }
    const selectedAccount = response.headers.get("X-FreeAPI-Account");
    if (body.stream) {
      const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = "";
      while (true) {
        const { value, done } = await reader.read(); if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const blocks = buffer.split(/\r?\n\r?\n/); buffer = blocks.pop() || "";
        for (const block of blocks) {
          const line = block.split(/\r?\n/).find((v) => v.startsWith("data:")); if (!line) continue;
          const payload = line.slice(5).trim(); if (!payload || payload === "[DONE]") continue;
          const event = JSON.parse(payload); if (event.error) throw new Error(event.error.message || event.error.type);
          const delta = event.choices?.[0]?.delta || {};
          if (delta.content) { answer += delta.content; setMarkdown(target, answer); }
          if (delta.reasoning_content) { reasoning += delta.reasoning_content; setReasoning(target.reasoning, reasoning); }
          $("messages").scrollTop = $("messages").scrollHeight;
        }
      }
    } else {
      const data = await response.json(); const message = data.choices?.[0]?.message || {}; answer = message.content || ""; reasoning = message.reasoning_content || ""; setMarkdown(target, answer); setReasoning(target.reasoning, reasoning);
    }
    state.history.push({ role: "user", content: text || "请分析图片" }, { role: "assistant", content: answer });
    $("requestMeta").textContent = `${body.model}${selectedAccount ? ` · 账号 ${selectedAccount}` : ""} · ${((performance.now() - started) / 1000).toFixed(1)}s · ${body.stream ? "流式" : "非流式"}`;
    state.images = []; $("imageInput").value = ""; renderImages();
    setTimeout(() => { loadOverview(); }, 500);
  } catch (error) {
    target.content.textContent = `请求失败：${error.message}`; target.content.className = "error-text"; toast(error.message, true);

  } finally { button.disabled = false; input.disabled = false; input.focus(); }
}

async function loadExceptions() {
  try {
    const [accounts, requests, alerts] = await Promise.all([api("/v1/providers/devin/accounts"), api("/v1/requests?limit=200"), api("/v1/alerts?status=open")]);
    state.accounts = accounts.data || [];
    const abnormalAccounts = state.accounts.filter((account) => !account.health?.enabled || account.health?.cooling_down || account.health?.last_error);
    const failedRequests = (requests.data || []).filter((row) => row.error_kind || ["failed", "timeout", "rate_limited", "login_required", "site_changed", "cancelled", "human_action_required"].includes(row.state));
    const metrics = $("exceptionMetrics"); metrics.replaceChildren(); metrics.append(
      metric("活动告警", alerts.data.length, "等待确认处理", alerts.data.length ? "warn" : "success"),
      metric("异常账号", abnormalAccounts.length, `${state.accounts.length} 个 Devin 账号`, abnormalAccounts.length ? "warn" : "success"),
      metric("冷却中", state.accounts.filter((a) => a.health?.cooling_down).length, "自动策略暂时跳过"),
      metric("已停用", state.accounts.filter((a) => a.health?.enabled === false).length, "需要手动重新启用"),
      metric("最近失败请求", failedRequests.length, "最近 200 条请求")
    );
    const alertBody = $("alertsTable"); alertBody.replaceChildren();
    if (!alerts.data.length) { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 6; td.className = "muted"; td.textContent = "当前没有活动告警"; tr.append(td); alertBody.append(tr); }
    alerts.data.forEach((alert) => { const tr = document.createElement("tr"); [formatTime(alert.created_at), alert.severity, alert.kind, alert.source, alert.message].forEach((value, index) => { const td = document.createElement("td"); if (index === 1) td.append(badge(value)); else td.textContent = value; if ([2, 3].includes(index)) td.className = "mono"; tr.append(td); }); const action = document.createElement("td"); const ack = document.createElement("button"); ack.textContent = "确认"; ack.addEventListener("click", () => acknowledgeAlert(alert.id)); action.append(ack); tr.append(action); alertBody.append(tr); });
    const tbody = $("exceptionAccounts"); tbody.replaceChildren();
    if (!abnormalAccounts.length) {
      const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 7; td.className = "muted"; td.textContent = "当前没有异常账号"; tr.append(td); tbody.append(tr);
    }
    abnormalAccounts.forEach((account) => {
      const health = account.health; const tr = document.createElement("tr");
      const cells = [account.id, health.enabled ? (health.cooling_down ? "cooling_down" : "enabled") : "disabled", health.consecutive_failures, health.last_error || "—", health.cooling_down ? `${Math.ceil(health.cooldown_remaining_s)}s` : "—", health.last_used_at ? formatTime(health.last_used_at) : "—"];
      cells.forEach((value, index) => { const td = document.createElement("td"); if (index === 0) td.className = "mono"; if (index === 1) td.append(badge(value)); else td.textContent = value; tr.append(td); });
      const action = document.createElement("td"); action.className = "table-actions";
      if (health.cooling_down) { const clear = document.createElement("button"); clear.textContent = "解除冷却"; clear.addEventListener("click", () => updateAccountHealth(account.id, { clear_cooldown: true })); action.append(clear); }
      const toggle = document.createElement("button"); toggle.textContent = health.enabled ? "停用" : "启用"; toggle.addEventListener("click", () => updateAccountHealth(account.id, { enabled: !health.enabled })); action.append(toggle); tr.append(action); tbody.append(tr);
    });
    renderRequestRows($("exceptionRequests"), failedRequests);
  } catch (error) {
    if (error.status === 404) {
      $("exceptionMetrics").replaceChildren(metric("Devin", "未启用", "没有可监测的 Devin 账号", "warn"));
      const requests = await api("/v1/requests?limit=200"); renderRequestRows($("exceptionRequests"), requests.data.filter((row) => row.error_kind));
    } else toast(error.message, true);
  }
}

async function acknowledgeAlert(id) { try { await api(`/v1/alerts/${id}/acknowledge`, { method: "POST" }); await loadExceptions(); } catch (error) { toast(error.message, true); } }

function appendLog(entry, updateCursor = true) {
  if (state.logsPaused && updateCursor) return;
  const container = $("logContainer"); const row = document.createElement("div"); row.className = `log-entry ${entry.level}`;
  const values = [new Date(entry.timestamp * 1000).toLocaleTimeString("zh-CN", { hour12: false }), entry.level.toUpperCase(), entry.logger, entry.message];
  const classes = ["log-time", "log-level", "log-name", "log-message"];
  values.forEach((value, index) => { const span = document.createElement("span"); span.className = classes[index]; span.textContent = value; row.append(span); });
  container.append(row); while (container.children.length > 500) container.firstElementChild.remove(); container.scrollTop = container.scrollHeight;
  if (updateCursor) state.logCursor = Math.max(state.logCursor, Number(entry.id) || 0);
}

async function loadLogHistory() {
  stopLogStream(); state.logsPaused = true; $("pauseLogs").textContent = "恢复实时";
  try { const level = $("logLevel").value; const data = await api(`/v1/logs/history?limit=500${level ? `&level=${encodeURIComponent(level)}` : ""}`); const container = $("logContainer"); container.replaceChildren(); data.data.forEach((entry) => appendLog(entry, false)); $("logStatus").textContent = `持久化历史 · 保留 ${data.retention_days} 天`; }
  catch (error) { toast(error.message, true); }
}

function stopLogStream() {
  if (state.logAbort) state.logAbort.abort();
  state.logAbort = null;
}

async function startLogStream(reset = false) {
  stopLogStream(); state.logsPaused = false; $("pauseLogs").textContent = "暂停";
  if (reset) { state.logCursor = 0; $("logContainer").replaceChildren(); }
  const level = $("logLevel").value; const suffix = level ? `&level=${encodeURIComponent(level)}` : "";
  try {
    if (!state.logCursor) { const initial = await api(`/v1/logs?limit=200${suffix}`); initial.data.forEach(appendLog); }
    const controller = new AbortController(); state.logAbort = controller;
    const response = await fetch(`/v1/logs/stream?since_id=${state.logCursor}${suffix}`, { headers: { Authorization: `Bearer ${TOKEN}` }, signal: controller.signal });
    if (!response.ok) throw new Error(`日志连接失败：HTTP ${response.status}`);
    $("logDot").className = "dot"; $("logStatus").textContent = "实时连接中";
    const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = "";
    while (true) {
      const { value, done } = await reader.read(); if (done) break; buffer += decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\r?\n\r?\n/); buffer = blocks.pop() || "";
      blocks.forEach((block) => { const line = block.split(/\r?\n/).find((part) => part.startsWith("data:")); if (line) appendLog(JSON.parse(line.slice(5).trim())); });
    }
  } catch (error) {
    if (error.name !== "AbortError") { $("logDot").className = "dot error"; $("logStatus").textContent = "连接已断开"; toast(error.message, true); }
  }
}

function toggleLogs() {
  if (state.logsPaused) { startLogStream(); return; }
  state.logsPaused = true; stopLogStream(); $("pauseLogs").textContent = "继续"; $("logDot").className = "dot muted"; $("logStatus").textContent = "已暂停";
}

function prepareCompatSelectors() {
  const models = $("compatModels");
  if (!models.options.length && state.models.length) {
    state.models.forEach((model, index) => { const option = document.createElement("option"); option.value = model.id; option.textContent = model.id; option.selected = ["devin-lite", "devin-normal"].includes(model.id) || (index === 0 && !state.models.some((m) => m.id === "devin-lite")); models.append(option); });
  }
  const accounts = $("compatAccount"); const existing = new Set([...accounts.options].map((o) => o.value));
  state.accounts.forEach((account) => { if (!existing.has(account.id)) { const option = document.createElement("option"); option.value = account.id; option.textContent = account.id; accounts.append(option); } });
}

function buildCompatibilityPlan() {
  const models = [...$("compatModels").selectedOptions].map((option) => option.value);
  if (!models.length) { toast("请至少选择一个模型", true); return; }
  const plan = [];
  models.forEach((model) => {
    if ($("compatBasic").checked) plan.push({ model, type: "非流式", sessions: 1 });
    if ($("compatStream").checked) plan.push({ model, type: "SSE 流式", sessions: 1 });
  });
  const featureModel = models[0];
  if ($("compatStructured").checked) plan.push({ model: featureModel, type: "JSON 结构化", sessions: 1 });
  if ($("compatTools").checked) plan.push({ model: featureModel, type: "工具调用两轮", sessions: 2 });
  state.compatPlan = plan;
  const container = $("compatPlan"); container.className = "compat-plan-list"; container.replaceChildren();
  plan.forEach((item) => { const row = document.createElement("div"); row.className = "compat-plan-item"; const text = document.createElement("span"); text.textContent = `${item.model} · ${item.type}`; const count = document.createElement("span"); count.className = "badge warn"; count.textContent = `${item.sessions} 会话`; row.append(text, count); container.append(row); });
  const total = plan.reduce((sum, item) => sum + item.sessions, 0); const totalRow = document.createElement("div"); totalRow.className = "notice"; totalRow.textContent = `预计创建 ${total} 个真实网页会话；测试项之间等待 10.2 秒。`; container.prepend(totalRow);
  $("runCompatPlan").disabled = !plan.length;
}

function compatHeaders(model) {
  const headers = { "Content-Type": "application/json", Authorization: `Bearer ${TOKEN}` };
  const selected = $("compatAccount").value; const owner = state.models.find((item) => item.id === model)?.owned_by;
  if (selected && owner === "freeapi/devin") headers["X-FreeAPI-Account"] = selected;
  return headers;
}

async function compatCompletion(body) {
  const started = performance.now(); const response = await fetch("/v1/chat/completions", { method: "POST", headers: compatHeaders(body.model), body: JSON.stringify(body) });
  if (!response.ok) { const data = await response.json().catch(() => ({})); throw new Error(data.detail?.message || data.detail || `HTTP ${response.status}`); }
  if (!body.stream) { const data = await response.json(); return { data, content: data.choices?.[0]?.message?.content || "", duration: (performance.now() - started) / 1000 }; }
  const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = "", content = "", chunks = 0;
  while (true) {
    const { value, done } = await reader.read(); if (done) break; buffer += decoder.decode(value, { stream: true }); const blocks = buffer.split(/\r?\n\r?\n/); buffer = blocks.pop() || "";
    for (const block of blocks) { const line = block.split(/\r?\n/).find((part) => part.startsWith("data:")); if (!line) continue; const raw = line.slice(5).trim(); if (!raw || raw === "[DONE]") continue; const event = JSON.parse(raw); if (event.error) throw new Error(event.error.message || event.error.type); const delta = event.choices?.[0]?.delta || {}; if (delta.content) content += delta.content; chunks += 1; }
  }
  return { content, chunks, duration: (performance.now() - started) / 1000 };
}

function addCompatResult(item, result, duration, detail) {
  const tr = document.createElement("tr"); [item.model, item.type].forEach((value) => { const td = document.createElement("td"); td.textContent = value; tr.append(td); });
  const status = document.createElement("td"); status.append(badge(result)); tr.append(status); const time = document.createElement("td"); time.className = "mono"; time.textContent = `${duration.toFixed(1)}s`; tr.append(time); const info = document.createElement("td"); info.textContent = String(detail || "").slice(0, 240); tr.append(info); $("compatResults").append(tr);
}

async function executeCompatibilityItem(item) {
  if (item.type === "非流式") { const result = await compatCompletion({ model: item.model, messages: [{ role: "user", content: "只回复：freeAPI basic OK" }], stream: false }); if (!result.content.trim()) throw new Error("回复为空"); return { duration: result.duration, detail: result.content }; }
  if (item.type === "SSE 流式") { const result = await compatCompletion({ model: item.model, messages: [{ role: "user", content: "只回复：freeAPI stream OK" }], stream: true }); if (!result.content.trim()) throw new Error("流式回复为空"); return { duration: result.duration, detail: `${result.chunks} chunks · ${result.content}` }; }
  if (item.type === "JSON 结构化") { const result = await compatCompletion({ model: item.model, messages: [{ role: "user", content: "返回 city 为上海、ok 为 true 的 JSON 对象。" }], response_format: { type: "json_object" }, stream: false }); const value = JSON.parse(result.content); if (!value.city) throw new Error("JSON 缺少 city"); return { duration: result.duration, detail: result.content }; }
  const tool = { type: "function", function: { name: "get_weather", description: "查询城市天气", parameters: { type: "object", properties: { city: { type: "string" } }, required: ["city"], additionalProperties: false } } };
  const prompt = "必须调用 get_weather 查询上海天气，不要直接回答。"; const started = performance.now();
  const first = await compatCompletion({ model: item.model, messages: [{ role: "user", content: prompt }], tools: [tool], tool_choice: { type: "function", function: { name: "get_weather" } }, stream: false });
  const call = first.data.choices?.[0]?.message?.tool_calls?.[0]; if (!call) throw new Error("未返回 tool_calls");
  const second = await compatCompletion({ model: item.model, messages: [{ role: "user", content: prompt }, { role: "assistant", content: null, tool_calls: [call] }, { role: "tool", tool_call_id: call.id, content: JSON.stringify({ city: "上海", weather: "晴", temp_c: 25 }) }], tools: [tool], tool_choice: "none", stream: false });
  if (!second.content.trim()) throw new Error("工具结果回传后的回答为空"); return { duration: (performance.now() - started) / 1000, detail: `${call.function.name} → ${second.content}` };
}

async function runCompatibilityPlan() {
  if (!state.compatPlan.length) return;
  const sessions = state.compatPlan.reduce((sum, item) => sum + item.sessions, 0);
  if (!window.confirm(`即将创建约 ${sessions} 个真实网页会话并消耗额度。确定执行吗？`)) return;
  $("runCompatPlan").disabled = true; $("compatResults").replaceChildren();
  for (let index = 0; index < state.compatPlan.length; index += 1) {
    const item = state.compatPlan[index]; const started = performance.now();
    try { const result = await executeCompatibilityItem(item); addCompatResult(item, "PASS", result.duration, result.detail); }
    catch (error) { addCompatResult(item, "FAIL", (performance.now() - started) / 1000, error.message); }
    if (index < state.compatPlan.length - 1) await new Promise((resolve) => setTimeout(resolve, 10200));
  }
  $("runCompatPlan").disabled = false; toast("兼容性测试执行完成"); loadOverview();
}

async function loadKeys() {
  try {
    const [data, usage] = await Promise.all([api("/v1/admin/api-keys"), api("/v1/admin/api-key-usage?days=30")]); const tbody = $("keysTable"); tbody.replaceChildren();
    if (!data.data.length) { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 9; td.className = "muted"; td.textContent = "尚未创建调用 API Key"; tr.append(td); tbody.append(tr); }
    data.data.forEach((key) => {
      const tr = document.createElement("tr");
      [key.name, `${key.prefix}…`, key.allowed_models.length ? key.allowed_models.join(", ") : "全部", `${key.active_requests}/${key.concurrency_limit}`, `${key.rate_limit_per_minute || "∞"} / ${key.daily_limit || "∞"}`, key.request_count, formatTime(key.last_used_at)].forEach((value, index) => { const td = document.createElement("td"); td.textContent = value; if ([1, 3, 4, 5].includes(index)) td.className = "mono"; tr.append(td); });
      const status = document.createElement("td"); status.append(badge(key.enabled ? "active" : "disabled")); tr.append(status);
      const actions = document.createElement("td"); actions.className = "table-actions"; const edit = document.createElement("button"); edit.textContent = "编辑"; edit.addEventListener("click", () => editKey(key)); const rotate = document.createElement("button"); rotate.textContent = "轮换"; rotate.addEventListener("click", () => rotateKey(key.id)); const toggle = document.createElement("button"); toggle.textContent = key.enabled ? "停用" : "启用"; toggle.addEventListener("click", () => setKeyState(key.id, !key.enabled)); const remove = document.createElement("button"); remove.textContent = "删除"; remove.addEventListener("click", () => deleteKey(key.id)); actions.append(edit, rotate, toggle, remove); tr.append(actions); tbody.append(tr);
    });
    const names = new Map(data.data.map((key) => [key.id, key.name])); const trend = $("keyUsageTable"); trend.replaceChildren();
    if (!usage.data.length) { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 4; td.className = "muted"; td.textContent = "暂无调用样本"; tr.append(td); trend.append(tr); }
    usage.data.slice(-200).reverse().forEach((row) => { const tr = document.createElement("tr"); [new Date(row.bucket * 1000).toLocaleDateString("zh-CN"), names.get(row.key_id) || row.key_id.slice(0, 8), row.model, row.requests].forEach((value, index) => { const td = document.createElement("td"); td.textContent = value; if (index > 0) td.className = "mono"; tr.append(td); }); trend.append(tr); });
  } catch (error) { toast(error.message, true); }
}

async function createKey() {
  const name = $("keyName").value.trim(); if (!name) { toast("请输入 Key 名称", true); return; }
  const models = $("keyModels").value.split(",").map((value) => value.trim()).filter(Boolean); const days = Number($("keyExpiryDays").value || 0);
  const body = { name, allowed_models: models, concurrency_limit: Number($("keyConcurrency").value || 1), rate_limit_per_minute: Number($("keyMinuteLimit").value || 0), daily_limit: Number($("keyDailyLimit").value || 0), expires_at: days ? Date.now() / 1000 + days * 86400 : null };
  try {
    const result = await api("/v1/admin/api-keys", { method: "POST", body: JSON.stringify(body) }); const target = $("newKeyResult"); target.replaceChildren(); target.className = "secret-result"; const warning = document.createElement("b"); warning.textContent = "请立即复制，关闭或刷新后无法再次查看"; const code = document.createElement("code"); code.textContent = result.key; const copy = document.createElement("button"); copy.textContent = "复制 Key"; copy.addEventListener("click", async () => { await navigator.clipboard.writeText(result.key); toast("API Key 已复制"); }); target.append(warning, code, copy); $("keyName").value = ""; await loadKeys();
  } catch (error) { toast(error.message, true); }
}

async function setKeyState(id, enabled) { try { await api(`/v1/admin/api-keys/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify({ enabled }) }); await loadKeys(); } catch (error) { toast(error.message, true); } }
async function editKey(key) {
  const name = window.prompt("Key 名称", key.name); if (name === null) return; const models = window.prompt("允许模型，逗号分隔；留空允许全部", key.allowed_models.join(", ")); if (models === null) return; const concurrency = window.prompt("最大并发", key.concurrency_limit); if (concurrency === null) return; const minute = window.prompt("每分钟上限，0 不限制", key.rate_limit_per_minute || 0); if (minute === null) return; const daily = window.prompt("每日上限，0 不限制", key.daily_limit || 0); if (daily === null) return;
  try { await api(`/v1/admin/api-keys/${encodeURIComponent(key.id)}`, { method: "PATCH", body: JSON.stringify({ name: name.trim(), allowed_models: models.split(",").map((value) => value.trim()).filter(Boolean), concurrency_limit: Number(concurrency), rate_limit_per_minute: Number(minute), daily_limit: Number(daily) }) }); toast("API Key 配置已更新"); await loadKeys(); }
  catch (error) { toast(error.message, true); }
}
async function rotateKey(id) {
  if (!window.confirm("轮换后旧 Key 会立即失效。确定继续吗？")) return;
  try { const result = await api(`/v1/admin/api-keys/${encodeURIComponent(id)}/rotate`, { method: "POST" }); const target = $("newKeyResult"); target.replaceChildren(); target.className = "secret-result"; const warning = document.createElement("b"); warning.textContent = "旧 Key 已失效；请立即复制新 Key"; const code = document.createElement("code"); code.textContent = result.key; const copy = document.createElement("button"); copy.textContent = "复制新 Key"; copy.addEventListener("click", async () => { await navigator.clipboard.writeText(result.key); toast("新 API Key 已复制"); }); target.append(warning, code, copy); await loadKeys(); }
  catch (error) { toast(error.message, true); }
}
async function deleteKey(id) { if (!window.confirm("删除后使用该 Key 的客户端会立即失去访问权限。确定删除吗？")) return; try { await api(`/v1/admin/api-keys/${encodeURIComponent(id)}`, { method: "DELETE" }); await loadKeys(); } catch (error) { toast(error.message, true); } }

async function renderApiUsage() {
  if (!state.models.length) { try { await loadModels(); } catch { /* toast already shown */ } }
  const baseUrl = `${location.origin}/v1`;
  const sample = state.models.find((m) => m.id.startsWith("devin"))?.id || state.models[0]?.id || "devin-normal";
  $("apiBaseUrl").textContent = baseUrl;
  const metrics = $("apiUsageMetrics"); metrics.replaceChildren(
    metric("Base URL", location.host, "OpenAI 兼容根路径 /v1", "accent"),
    metric("可用模型", state.models.length, "见下方列表"),
    metric("鉴权方式", "Bearer Key", "在 API Keys 页创建")
  );
  const curlChat = `curl ${baseUrl}/chat/completions \\
  -H "Authorization: Bearer $FREEAPI_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${sample}",
    "messages": [{"role": "user", "content": "你好"}]
  }'`;
  const curlStream = `curl -N ${baseUrl}/chat/completions \\
  -H "Authorization: Bearer $FREEAPI_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "${sample}",
    "stream": true,
    "messages": [{"role": "user", "content": "写一首短诗"}]
  }'`;
  const pythonSdk = `from openai import OpenAI

client = OpenAI(
    base_url="${baseUrl}",
    api_key="FREEAPI_KEY",  # 在 API Keys 页创建的 freeapi_ 开头的 Key
)

resp = client.chat.completions.create(
    model="${sample}",
    messages=[{"role": "user", "content": "你好"}],
    stream=True,
)
for chunk in resp:
    print(chunk.choices[0].delta.content or "", end="")`;
  $("apiCurlChat").textContent = curlChat;
  $("apiCurlStream").textContent = curlStream;
  $("apiPythonSdk").textContent = pythonSdk;
  const tbody = $("apiModelsTable"); tbody.replaceChildren();
  if (!state.models.length) { const tr = document.createElement("tr"); const td = document.createElement("td"); td.colSpan = 3; td.className = "muted"; td.textContent = "暂无模型；请确认已挂载适配器"; tr.append(td); tbody.append(tr); }
  state.models.forEach((model) => {
    const tr = document.createElement("tr");
    const id = document.createElement("td"); id.className = "mono"; id.textContent = model.id; tr.append(id);
    const owner = document.createElement("td"); owner.append(badge(model.owned_by.replace("freeapi/", ""))); tr.append(owner);
    const act = document.createElement("td"); const copy = document.createElement("button"); copy.textContent = "复制 id"; copy.addEventListener("click", async () => { try { await navigator.clipboard.writeText(model.id); toast(`已复制 ${model.id}`); } catch { toast("浏览器未允许访问剪贴板", true); } }); act.append(copy); tr.append(act);
    tbody.append(tr);
  });
}

async function copyApiSnippet(targetId) {
  const el = $(targetId); if (!el) return;
  try { await navigator.clipboard.writeText(el.textContent || ""); toast("已复制到剪贴板"); }
  catch { toast("浏览器未允许访问剪贴板", true); }
}

async function loadRouting() {
  try { const data = await api("/v1/admin/model-routing"); $("routingDefault").value = data.default_model || ""; $("routingAliases").value = JSON.stringify(data.aliases || {}, null, 2); $("routingFallbacks").value = JSON.stringify(data.fallbacks || {}, null, 2); }
  catch (error) { toast(error.message, true); }
}

async function saveRouting() {
  try {
    const body = { default_model: $("routingDefault").value.trim(), aliases: JSON.parse($("routingAliases").value || "{}"), fallbacks: JSON.parse($("routingFallbacks").value || "{}") };
    await api("/v1/admin/model-routing", { method: "PUT", body: JSON.stringify(body) }); toast("模型路由配置已保存"); await loadModels();
  } catch (error) { toast(error instanceof SyntaxError ? "路由配置不是有效 JSON" : error.message, true); }
}

async function loadSystem() {
  try {
    const data = await api("/v1/admin/system"); const metrics = $("systemMetrics"); metrics.replaceChildren(); metrics.append(metric("版本", data.version, "freeAPI"), metric("运行时间", `${Math.floor(data.uptime_s / 60)} 分钟`, `${data.uptime_s}s`), metric("适配器", data.adapters.length, data.adapters.join(", "), "accent"), metric("API Keys", data.api_key_count, "调用凭据"), metric("数据库", `${(data.database_size_bytes / 1024).toFixed(1)} KB`, "SQLite")); const details = $("systemDetails"); details.replaceChildren(); [["监听地址", `${data.host}:${data.port}`], ["Schema 版本", data.schema_version], ["默认模型", data.default_model || "未设置"], ["数据库", data.database], ["浏览器 Profile", data.profile_root]].forEach(([label, value]) => { const row = document.createElement("div"); row.className = "status-row"; const b = document.createElement("b"); b.textContent = label; const code = document.createElement("code"); code.textContent = value; row.append(b, code); details.append(row); }); $("logPersistenceEnabled").checked = data.log_persistence; $("logRetentionDays").value = data.log_retention_days;
  } catch (error) { toast(error.message, true); }
}

async function saveLogConfig() {
  try { await api("/v1/admin/log-config", { method: "PUT", body: JSON.stringify({ enabled: $("logPersistenceEnabled").checked, retention_days: Number($("logRetentionDays").value || 7) }) }); toast("日志保留配置已保存"); }
  catch (error) { toast(error.message, true); }
}

async function restoreDatabase() {
  const file = $("restoreDatabaseFile").files[0]; if (!file) { toast("请选择 SQLite 备份文件", true); return; }
  if (!window.confirm("恢复会覆盖当前数据库配置和元数据。确认继续吗？")) return;
  try { const response = await fetch("/v1/admin/restore", { method: "POST", headers: { Authorization: `Bearer ${TOKEN}`, "X-FreeAPI-Confirm": "restore", "Content-Type": "application/vnd.sqlite3" }, body: file }); const data = await response.json().catch(() => ({})); if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`); toast("数据库恢复完成，请重启 freeapi serve"); }
  catch (error) { toast(error.message, true); }
}

async function backupDatabase() {
  try {
    const response = await fetch("/v1/admin/backup", { headers: { Authorization: `Bearer ${TOKEN}` } }); if (!response.ok) throw new Error(`HTTP ${response.status}`); const disposition = response.headers.get("Content-Disposition") || ""; const match = disposition.match(/filename="?([^";]+)"?/); const url = URL.createObjectURL(await response.blob()); const link = document.createElement("a"); link.href = url; link.download = match?.[1] || "freeapi-backup.sqlite"; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); toast("数据库备份已生成");
  } catch (error) { toast(error.message, true); }
}

function clearChat() {
  state.history = []; state.images = []; $("messages").innerHTML = '<div class="empty"><b>开始测试</b><span>选择模型并发送一条消息。请求会创建临时网页会话并在完成后清理。</span></div>'; $("requestMeta").textContent = ""; renderImages();
}

$("refreshOverview").addEventListener("click", loadOverview);
$("refreshRequests").addEventListener("click", loadRequests);
$("exportRequestsCsv").addEventListener("click", () => downloadRequests("csv"));
$("exportRequestsJson").addEventListener("click", () => downloadRequests("json"));
$("refreshAccounts").addEventListener("click", () => loadAccounts(false));
$("addAccount").addEventListener("click", addAccount);
$("batchAddAccounts").addEventListener("click", openBatchAccountDialog);
$("startBatchAccounts").addEventListener("click", startBatchAccounts);
$("cancelBatchAccounts").addEventListener("click", cancelBatchAccounts);
$("closeBatchAccounts").addEventListener("click", closeBatchAccountDialog);
$("batchAccountDialog").addEventListener("cancel", (event) => { event.preventDefault(); closeBatchAccountDialog(); });
$("startAssistedLogin").addEventListener("click", startAssistedLogin);
$("cancelAssistedLogin").addEventListener("click", cancelAssistedLogin);
$("deleteLoginCredentials").addEventListener("click", deleteLoginCredentials);
$("openLoginBrowser").addEventListener("click", openLoginBrowser);
$("closeLoginDialog").addEventListener("click", closeLoginDialog);
$("loginDialog").addEventListener("cancel", (event) => { event.preventDefault(); closeLoginDialog(); });
$("loginDialog").addEventListener("close", stopLoginPolling);
$("refreshUsage").addEventListener("click", () => loadAccounts(true));
$("refreshUsageHistory").addEventListener("click", loadUsageHistory);
$("refreshExceptions").addEventListener("click", loadExceptions);
$("statsRange").addEventListener("change", loadStats);
$("closeDetail").addEventListener("click", closeRequestDetail);
$("copyDetailId").addEventListener("click", copyDetailId);
$("cancelDetail").addEventListener("click", cancelDetailRequest);
$("retryDetail").addEventListener("click", retryDetailRequest);
$("drawerBackdrop").addEventListener("click", closeRequestDetail);
$("buildCompatPlan").addEventListener("click", buildCompatibilityPlan);
$("runCompatPlan").addEventListener("click", runCompatibilityPlan);
$("pauseLogs").addEventListener("click", toggleLogs);
$("loadLogHistory").addEventListener("click", loadLogHistory);
$("clearLogs").addEventListener("click", () => { $("logContainer").replaceChildren(); });
$("logLevel").addEventListener("change", () => startLogStream(true));
$("savePoolConfig").addEventListener("click", updatePoolConfig);
$("refreshKeys").addEventListener("click", loadKeys);
$("createKey").addEventListener("click", createKey);
$("refreshApiUsage").addEventListener("click", renderApiUsage);
document.querySelectorAll(".api-copy").forEach((el) => el.addEventListener("click", () => copyApiSnippet(el.dataset.copyTarget)));
$("saveRouting").addEventListener("click", saveRouting);
$("refreshSystem").addEventListener("click", loadSystem);
$("backupDatabase").addEventListener("click", backupDatabase);
$("saveLogConfig").addEventListener("click", saveLogConfig);
$("restoreDatabase").addEventListener("click", restoreDatabase);
$("modelSearch").addEventListener("input", renderModels);
$("modelSelect").addEventListener("change", updateAccountVisibility);
$("sendButton").addEventListener("click", sendChat);
$("clearChat").addEventListener("click", clearChat);
$("promptInput").addEventListener("keydown", (event) => { if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); sendChat(); } });
$("imageInput").addEventListener("change", async (event) => { try { await addImages(event.target.files); event.target.value = ""; } catch { toast("读取图片失败", true); } });
$("promptInput").addEventListener("paste", async (event) => {
  const files = [...(event.clipboardData?.items || [])].filter((item) => item.kind === "file" && item.type.startsWith("image/")).map((item) => item.getAsFile()).filter(Boolean);
  if (!files.length) return;
  event.preventDefault();
  try { const n = await addImages(files); if (n) toast(`已添加 ${n} 张图片`); } catch { toast("读取图片失败", true); }
});

const initialPage = location.hash.slice(1);
if (["playground", "accounts", "models", "requests", "exceptions", "logs", "stats", "compat", "keys", "apiusage", "routing", "system"].includes(initialPage)) showPage(initialPage);
Promise.all([loadModels(), loadAccounts(false), loadOverview()]);
setInterval(() => { if (!document.hidden) loadOverview(); }, 30000);
