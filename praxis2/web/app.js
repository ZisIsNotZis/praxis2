"use strict";

const byId = (id) => document.getElementById(id);
const cards = byId("cards");
const completedToggle = byId("completed-toggle");
const logs = byId("logs");
const latest = byId("latest");
const input = byId("input");
const composer = byId("composer");
const divider = byId("sidebar-divider");
const drafts = new Map();
let overview;
let timingObservedAt = 0;
let agentClocks = [];
let selected = ".";
let statusTag;
let requestedRows = -1;
let displayedRows = [];
let firstIndex = 0;
let viewingFeedback = false;
let activityView = false;
const traceToggle = byId("trace-toggle");

function trajectoryPath() {
  return "trajectory?path=" + encodeURIComponent(selected) + (activityView ? "" : "&view=conversation");
}

function displayState(agent) {
  const reason = agent.status_reason;
  if (reason === "scheduled" && agent.wake_in_s > 0) return "Scheduled";
  return ({timer: "Reminder set", dependency: "Waiting", external_wait: "Waiting for input",
    goal_required: "Scope unresolved", scope: "Not scheduled", retry: "Retry pending",
    executing: "Working", delivered: "Delivered", context_blocked: "Context full",
    review: "Needs review", missing_records: "Records unavailable"})[reason] ||
    ({run: "Working", wait: "Waiting", pause: "Paused", done: "Delivered"})[agent.status] || agent.status;
}

function showActivity(enabled) {
  activityView = enabled;
  traceToggle.setAttribute("aria-pressed", String(enabled));
  traceToggle.textContent = enabled ? "Show conversation" : "Show activity";
  viewingFeedback = false;
  displayedRows = [];
  requestedRows = -1;
  firstIndex = 0;
  logs.replaceChildren();
}

traceToggle.addEventListener("click", () => {
  showActivity(!activityView);
  loadRows(true).catch(showError);
});
let refreshing = false;
let loadingEarlier = false;
let loadingRows = 0;
let loadId = 0;
let sending = false;
let instructionRequest = 0;
let showCompleted = false;

async function api(path, data) {
  const response = await fetch("/api/" + path, data === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed");
  return result;
}

function elapsed(ms) {
  if (ms == null) return "—";
  const seconds = Math.floor(ms / 1000);
  if (seconds >= 3600) return Math.floor(seconds / 3600) + "h" + Math.floor(seconds % 3600 / 60) + "m";
  if (seconds >= 60) return Math.floor(seconds / 60) + "m" + (seconds % 60) + "s";
  return seconds + "s";
}

function yuan(nano) {
  const fen = Math.floor((nano + 5_000_000) / 10_000_000);
  return "¥" + (fen / 100).toFixed(2);
}

function cacheRate(usage) {
  return usage?.prompt_tokens ? (usage.cache_hit_tokens / usage.prompt_tokens * 100).toFixed(1) + "%" : "—";
}

function costTip(usage) {
  if (!usage) return "—";
  const parts = { input_hit: "Cached input", input_miss: "Uncached input", output: "Output",
    search: "Search", fetch: "Fetch" };
  const lines = Object.entries(parts).map(([part, label]) => {
    const share = usage.cost_nano
      ? ((usage.billing_nano[part] || 0) / usage.cost_nano * 100).toFixed(1) + "%" : "—";
    return label + " " + share;
  });
  if (usage.priced !== usage.requests) lines.push("Priced " + usage.priced + "/" + usage.requests + " requests");
  return lines.join("\n");
}

function contextTip(usage, windowTokens) {
  const parts = Object.entries(usage.context_parts || {});
  const sum = parts.reduce((total, [, count]) => total + count, 0);
  const labels = { system: "System", tool_specs: "Tools", user: "User", compact: "Working memory",
    event: "Event", assistant: "Assistant history", assistant_text: "Assistant output",
    tool_call: "Tool call", tool: "Tool result" };
  const lines = [windowTokens && usage.prompt_tokens != null
    ? "Context " + usage.prompt_tokens.toLocaleString() + " / " + windowTokens.toLocaleString() + " tokens"
    : "No context measurement yet"];
  if (sum) {
    lines.push("Projected text by length");
    for (const [key, count] of parts) {
      if (count) lines.push((labels[key] || key) + " " + (count / sum * 100).toFixed(1) + "%");
    }
  }
  if (Number.isInteger(usage.replayed_reasoning_chars)) {
    lines.push("Plaintext reasoning replayed " + usage.replayed_reasoning_chars.toLocaleString() + " chars");
  }
  if (Number.isInteger(usage.native_replay_items)) {
    lines.push("Native replay " + usage.native_replay_items.toLocaleString() + " items");
  }
  return lines.join("\n");
}

function metric(kind, text, title) {
  const node = element("span", "metric " + kind, text);
  node.title = title;
  return node;
}

function agentTime(kind, duration, afterCompact, ticking) {
  const node = metric(kind, elapsed(duration), "Since last compaction: " + elapsed(afterCompact));
  if (ticking) {
    agentClocks.push({node, base: afterCompact ?? duration, afterCompact: afterCompact != null});
  }
  return node;
}

function updateAgentClocks() {
  const delta = Math.max(0, performance.now() - timingObservedAt);
  for (const {node, base, afterCompact} of agentClocks) {
    const display = elapsed(base + delta);
    if (afterCompact) {
      const title = "Since last compaction: " + display;
      if (title !== node.title) node.title = title;
    } else if (display !== node.textContent) {
      node.textContent = display;
    }
  }
}

const branchOpen = new Map();
const lastBusy = new Map();
const agentPreviews = new Map();

function cachedPreview(agent) {
  const preview = agentPreviews.get(agent.path);
  return preview?.rows === agent.rows && preview.directory === agent.directory ? preview : null;
}

function loadPreview(agent) {
  const existing = cachedPreview(agent);
  if (existing) return existing.request;
  const preview = {rows: agent.rows, directory: agent.directory};
  preview.request = api("preview?path=" + encodeURIComponent(agent.path)).then((value) => {
    preview.value = value;
    return value;
  }, (error) => {
    if (agentPreviews.get(agent.path) === preview) agentPreviews.delete(agent.path);
    throw error;
  });
  agentPreviews.set(agent.path, preview);
  return preview.request;
}

function processRow(process, depth) {
  const row = element("div", "card process-row");
  row.dataset.pid = process.pid;
  const name = element("div", "agent-name");
  name.style.setProperty("--depth", Math.min(depth, 16));
  const full = process.argv.map((arg) => /\s/.test(arg) ? JSON.stringify(arg) : arg).join(" ");
  const command = element("span", "process-command", process.name ? process.name + " · " + full : full);
  command.title = process.reason ? full + "\n---\n" + process.reason : full;
  const icon = element("span", "triangle-spacer", "⚙︎");
  icon.title = "Process";
  name.append(icon, command);
  const started = Date.parse(process.started_at);
  const status = element("span", "status " + process.status, process.status);
  if (process.background) status.title = "Managed in the background";
  const work = metric("process-time", elapsed(Math.max(0, Date.now() - started)),
    displayTimestamp(new Date(started)));
  work.dataset.started = started;
  row.append(name, status, work);
  return row;
}

function memoryRow(agent, memory, depth) {
  const row = element("div", "card process-row");
  const name = element("div", "agent-name");
  name.style.setProperty("--depth", Math.min(depth, 16));
  const timed = memory.due != null;
  const label = element("span", "process-command", memory.name);
  const title = (note) => [note.name + " · " + (note.characters ?? [...note.content].length) + " characters",
    note.content, note.reason].filter(Boolean).join("\n---\n");
  label.title = title(memory);
  if (memory.content == null) {
    const params = new URLSearchParams({ path: agent.path, name: memory.name });
    let request;
    const load = () => {
      request ??= api("memory?" + params).then((note) => {
        label.title = title(note);
      }, () => { request = undefined; });
    };
    label.addEventListener("pointerenter", load);
  }
  name.append(element("span", "triangle-spacer", timed ? "◷" : "◇"), label);
  row.append(name);
  if (timed) {
    const due = memory.due * 1000;
    const clock = metric("process-time", elapsed(Math.max(0, due - Date.now())), "Time until next reminder");
    clock.dataset.due = due;
    row.append(clock, metric("non-idle-time", (memory.forever ?? (memory.remaining == null)) ? "Recurring" : "Once", "Reminder type"));
  }
  return row;
}

function renderCards() {
  agentClocks = [];
  const agents = [...overview.agents].sort((a, b) => a.path.localeCompare(b.path));
  completedToggle.hidden = !agents.some((agent) => agent.status === "done");
  const paths = new Set(agents.map((a) => a.path));
  for (const path of agentPreviews.keys()) if (!paths.has(path)) agentPreviews.delete(path);
  const children = Map.groupBy(agents, (a) => paths.has(a.parent) ? a.parent : null);
  const processes = Map.groupBy(overview.processes, (p) => p.agent);
  const focusedPath = document.activeElement?.dataset.path;
  const focusedKind = document.activeElement?.className;
  const fragment = document.createDocumentFragment();
  let focused;
  for (const agent of agents) {
    const busy = agent.status === "run" || agent.status === "wait";
    if (!lastBusy.has(agent.path)) branchOpen.set(agent.path, busy || agent.path === selected);
    else if (busy !== lastBusy.get(agent.path)) branchOpen.set(agent.path, busy);
    lastBusy.set(agent.path, busy);
  }
  function add(agent, depth) {
    const branch = children.get(agent.path);
    if (!showCompleted && agent.status === "done") {
      for (const child of branch || []) add(child, depth);
      return;
    }
    const card = element("div", "card");
    card.dataset.path = agent.path;
    card.setAttribute("aria-current", String(agent.path === selected));
    const running = processes.get(agent.path) || [];
    const memories = agent.work?.memories || [];
    const open = branchOpen.get(agent.path);
    const name = element("div", "agent-name");
    name.style.setProperty("--depth", Math.min(depth, 16));
    if (branch || running.length || memories.length) {
      const triangle = element("button", "triangle", open ? "▾" : "▸");
      triangle.type = "button";
      triangle.dataset.path = agent.path;
      triangle.setAttribute("aria-expanded", String(open));
      triangle.setAttribute("aria-label", (open ? "Collapse " : "Expand ") + agent.directory);
      triangle.addEventListener("click", () => {
        branchOpen.set(agent.path, !open);
        renderCards();
      });
      name.append(triangle);
      if (agent.path === focusedPath && focusedKind === "triangle") focused = triangle;
    } else {
      name.append(element("span", "triangle-spacer"));
    }
    const path = element("button", "path", depth ? agent.label : agent.directory);
    path.type = "button";
    path.dataset.path = agent.path;
    const label = depth ? agent.label : agent.directory;
    const displayPreview = (preview) => {
      path.title = [label, preview?.summary, preview?.reply].filter(Boolean).join("\n---\n");
    };
    displayPreview(cachedPreview(agent)?.value);
    const showPreview = async () => {
      try {
        displayPreview(await loadPreview(agent));
      } catch { /* Keep the path tooltip if the local server is unavailable. */ }
    };
    path.addEventListener("mouseenter", showPreview, {once: true});
    path.addEventListener("focus", showPreview, {once: true});
    path.addEventListener("click", () => choose(agent.path));
    name.append(path);
    const status = element("span", "status " + agent.status, displayState(agent));
    const statusDetails = [];
    if (agent.status_reason) statusDetails.push({external_wait: "Waiting for an outside change"}[agent.status_reason] || agent.status_reason.replaceAll("_", " "));
    if (agent.last_goal_commit) statusDetails.push("Goal completion commit " + agent.last_goal_commit);
    const dependencies = agent.waiting_for || [];
    if (dependencies.length) {
      statusDetails.push("Waiting for " + dependencies.map(item => item.path || item.name || item.pid).join(", "));
    }
    if (agent.pending) statusDetails.push(agent.pending + " pending writes");
    if (agent.model_retry_at != null) {
      statusDetails.push("Next check: " + new Date(agent.model_retry_at * 1000).toLocaleString());
      if (agent.capacity_available_at != null && agent.capacity_available_at > agent.model_retry_at) {
        statusDetails.push("Known retry: " + new Date(agent.capacity_available_at * 1000).toLocaleString());
      }
    }
    status.title = statusDetails.join(" · ");
    const usage = agent.usage;
    const windowTokens = usage?.context_window ?? overview.context_window;
    const percent = windowTokens && usage?.prompt_tokens != null ? usage.prompt_tokens / windowTokens * 100 : null;
    const context = metric("context", percent == null ? "—" : percent.toFixed(1) + "%", contextTip(usage || {}, windowTokens));
    const epoch = agent.since_compact;
    const cache = metric("cache", cacheRate(agent.before_compact), "Since last compaction: " + cacheRate(epoch));
    const charges = epoch || agent.before_compact;
    const completePrice = charges && charges.priced === charges.requests;
    const costValue = Number.isFinite(charges?.cost_nano) && (charges.priced || completePrice)
      ? (completePrice ? "" : "≥") + yuan(charges.cost_nano) : "—";
    const cost = metric("cost", costValue, costTip(charges));
    const timing = agent.timing;
    const work = agentTime("work-time", timing?.run_ms, timing?.run_since_compact_ms, timing?.run_live);
    const nonIdle = agentTime("non-idle-time", timing?.non_idle_ms, timing?.non_idle_since_compact_ms, timing?.non_idle_live);
    card.append(name, status, context, cache, cost, work, nonIdle);
    fragment.append(card);
    if (agent.path === focusedPath && focusedKind === "path") focused = path;
    if (open) {
      for (const process of running) fragment.append(processRow(process, depth + 1));
      for (const memory of memories) fragment.append(memoryRow(agent, memory, depth + 1));
      for (const child of branch || []) add(child, depth + 1);
    }
  }
  for (const agent of children.get(null) || []) add(agent, 0);
  cards.replaceChildren(fragment);
  updateAgentClocks();
  focused?.focus({ preventScroll: true });
}

completedToggle.addEventListener("click", () => {
  showCompleted = !showCompleted;
  completedToggle.setAttribute("aria-expanded", String(showCompleted));
  completedToggle.title = showCompleted ? "Hide completed agents" : "Show completed agents";
  completedToggle.setAttribute("aria-label", completedToggle.title);
  renderCards();
});

function currentAgent() {
  return overview?.agents.find((a) => a.path === selected);
}

function renderConversationName() {
  const agent = currentAgent();
  const directory = agent?.directory || "Workspace";
  const details = agent?.blocked_on || (agent?.waiting_for || []).map(d => d.path || d.name || d.pid).join(", ");
  byId("outcome-state").textContent = agent ? [displayState(agent), details].filter(Boolean).join(" · ") : "";
  byId("conversation-name").textContent = directory;
  byId("conversation-name").title = directory;
  input.setAttribute("aria-label", "Goal or update · " + directory);
}

function atBottom() {
  return logs.scrollHeight - logs.scrollTop - logs.clientHeight < 35;
}

function toBottom() {
  logs.scrollTop = logs.scrollHeight;
  latest.hidden = true;
}

function redraw() {
  const opened = new Set([...logs.querySelectorAll("details[open]")].map((node) => node.dataset.key));
  logs.replaceChildren(renderRows(displayedRows, firstIndex, opened));
}

async function loadRows(force = false, focus = null) {
  const agent = currentAgent();
  if (!agent || (!force && (loadingRows || loadingEarlier || (activityView ? agent.rows : agent.conversation_rows) === requestedRows))) return;
  if (!force && displayedRows.length && (viewingFeedback || !atBottom())) {
    latest.hidden = false;
    return;
  }
  const token = ++loadId;
  loadingRows = token;
  loadingEarlier = false;
  const end = firstIndex + displayedRows.length;
  const tail = focus == null ? (!force && displayedRows.length ? `&after=${end}` : "")
    : `&before=${focus + 10}`;
  let page;
  try {
    page = await api(trajectoryPath() + "&limit=100" + tail);
  } finally {
    if (loadingRows === token) loadingRows = 0;
  }
  if (token !== loadId) return;
  if (force) viewingFeedback = focus != null;
  requestedRows = page.total;
  if (displayedRows.length && page.start <= end && end <= page.end && !force) {
    const delta = page.rows.slice(end - page.start);
    displayedRows.push(...delta);
    const earlierCalls = delta.some((entry) => entry.role === "tool") &&
      displayedRows.slice(0, -delta.length).at(-1)?.role === "assistant";
    if (earlierCalls) redraw();
    else logs.append(renderRows(delta, end));
  } else {
    displayedRows = page.rows;
    firstIndex = page.start;
    redraw();
  }
  toBottom();
  if (focus != null) {
    latest.hidden = false;
    const entry = page.rows[focus - page.start];
    if (entry?.tool_call_id) {
      const call = [...logs.querySelectorAll("details[data-key]")].find(
        node => node.dataset.key === "tool:" + entry.tool_call_id);
      if (call) {
        call.open = true;
        call.scrollIntoView({ block: "center" });
      }
    }
    return;
  }
  if (logs.scrollHeight <= logs.clientHeight + 1) loadEarlier().catch(showError);
}

async function loadEarlier() {
  if (loadingRows || loadingEarlier || firstIndex <= 0) return;
  const token = loadId;
  const path = trajectoryPath();
  loadingEarlier = true;
  try {
    let height;
    do {
      const page = await api(path + "&limit=100&before=" + firstIndex);
      if (token !== loadId) return;
      height = logs.scrollHeight;
      const position = logs.scrollTop;
      const calls = new Set(page.rows.flatMap((entry) => (entry.tool_calls || []).map((call) => call.id)));
      const results = calls.size ? displayedRows.filter((entry) => entry.role === "tool" &&
        calls.has(entry.tool_call_id)) : [];
      const older = renderRows(page.rows, page.start, undefined, results);
      if (results.length) {
        for (const node of logs.querySelectorAll("[data-tool-result-id]")) {
          if (calls.has(node.dataset.toolResultId)) node.remove();
        }
      }
      displayedRows = [...page.rows, ...displayedRows];
      firstIndex = page.start;
      logs.prepend(older);
      logs.scrollTop = position + logs.scrollHeight - height;
    } while (firstIndex > 0 && (logs.scrollHeight <= logs.clientHeight + 1 ||
      (logs.scrollTop < 45 && logs.scrollHeight === height)));
  } finally {
    if (token === loadId) loadingEarlier = false;
  }
}

function resizeInput() {
  input.style.height = "0px";
  input.style.height = input.scrollHeight + 2 + "px";
  composer.parentElement.style.setProperty("--compose-height", composer.offsetHeight + "px");
}

function choose(path, focus = null) {
  if (path === selected && focus == null) return;
  drafts.set(selected, input.value);
  selected = path;
  showActivity(focus != null);
  refreshBalance();
  renderConversationName();
  byId("system-prompt").textContent = "";
  byId("tool-list").textContent = "";
  branchOpen.set(path, true);
  input.value = drafts.get(path) || "";
  resizeInput();
  renderCards();
  displayedRows = [];
  firstIndex = 0;
  requestedRows = -1;
  latest.hidden = true;
  logs.replaceChildren();
  loadRows(true, focus).catch(showError);
}

function status(text = "", error = false) {
  const node = byId("send-status");
  node.hidden = !text;
  node.textContent = text;
  node.classList.toggle("error", error);
}

function showError(error) {
  status(error.message, true);
}

const sidebar = cards.parentElement;
const frame = sidebar.parentElement;
const savedWidth = Number(localStorage.getItem("praxis2.sidebar-width"));
if (savedWidth > 0) frame.style.setProperty("--sidebar-width", savedWidth + "px");

function setSidebarWidth(width) {
  const limit = Math.min(innerWidth * .72, innerWidth - 240);
  const pixels = Math.round(Math.max(246, Math.min(width, limit)));
  frame.style.setProperty("--sidebar-width", pixels + "px");
  divider.setAttribute("aria-valuetext", pixels + " pixels");
}

let drag;
divider.addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  drag = { pointer: event.pointerId, x: event.clientX, width: sidebar.offsetWidth };
  divider.setPointerCapture(event.pointerId);
  frame.classList.add("resizing");
});
divider.addEventListener("pointermove", (event) => {
  if (drag?.pointer === event.pointerId) setSidebarWidth(drag.width + event.clientX - drag.x);
});
divider.addEventListener("lostpointercapture", () => {
  if (!drag) return;
  drag = null;
  frame.classList.remove("resizing");
  localStorage.setItem("praxis2.sidebar-width", sidebar.offsetWidth);
});
divider.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  event.preventDefault();
  setSidebarWidth(sidebar.offsetWidth + (event.key === "ArrowLeft" ? -16 : 16));
  localStorage.setItem("praxis2.sidebar-width", sidebar.offsetWidth);
});

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const response = await fetch("/api/status?view=sidebar&notes=metadata", { cache: "no-store",
      headers: statusTag ? { "If-None-Match": statusTag } : {} });
    if (response.status !== 304) {
      if (!response.ok) throw new Error("Status request failed");
      const next = await response.json();
      const tag = response.headers.get("ETag");
      const changed = !overview || overview.revision !== next.revision || statusTag !== tag;
      overview = next;
      statusTag = tag;
      if (selected !== "." && !next.agents.some((agent) => agent.path === selected)) {
        choose(".");
        return;
      }
      if (changed) {
        timingObservedAt = performance.now();
        renderCards();
      }
      const hold = byId("scheduling-hold");
      hold.hidden = !next.scheduling_held && !next.workspace_storage_unavailable;
      hold.textContent = next.workspace_storage_unavailable ? "Workspace temporarily unavailable" : {
        checking: "Checking balance", balance_reserve: "Balance reserve reached", balance_unavailable: "Balance temporarily unknown",
        credentials_unavailable: "Waiting for model credentials", balance_insufficient: "Waiting for model balance",
        chatgpt_usage_limit: "Waiting for ChatGPT quota"
      }[next.scheduling_hold_reason] || "Scheduling held";
      renderReview(next.review);
      renderConversationName();
    }
    if (byId("send-status").textContent === "Disconnected") status();
    if (!overview?.workspace_storage_unavailable) await loadRows();
  } catch {
    status("Disconnected", true);
  } finally {
    refreshing = false;
  }
}

latest.addEventListener("click", () => loadRows(true).catch(showError));
logs.addEventListener("scroll", () => {
  if (logs.scrollTop < 45) loadEarlier().catch(showError);
}, { passive: true });
input.addEventListener("input", resizeInput);
input.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  if (event.ctrlKey || event.metaKey) {
    input.setRangeText("\n", input.selectionStart, input.selectionEnd, "end");
    resizeInput();
  } else if (!event.repeat && input.value.trim()) {
    composer.requestSubmit();
  }
});
composer.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = input.value;
  if (!text.trim() || sending) return;
  const path = selected;
  sending = true;
  status();
  try {
    const result = await api("input", { path, content: text.trim() });
    if (selected === path && input.value === text) {
      input.value = "";
      resizeInput();
    }
    if (drafts.get(path) === text) drafts.delete(path);
    if (result.status === "queued") status("Queued");
    await refresh();
  } catch (error) {
    showError(error);
  } finally {
    sending = false;
  }
});
resizeInput();
refresh();
setInterval(refresh, 1250);
async function loadInstructions() {
  const target = selected;
  const request = ++instructionRequest;
  try {
    const data = await api("instructions?path=" + encodeURIComponent(target));
    if (target !== selected || request !== instructionRequest) return;
    byId("system-prompt").textContent = data.system;
    byId("tool-list").textContent = data.tools.map(({ function: tool }) => {
      const { properties = {}, required = [] } = tool.parameters;
      const parameters = Object.entries(properties).map(([name, setting]) =>
        `  ${name}${required.includes(name) ? " *" : ""}  ${JSON.stringify(setting)}`);
      return [`${tool.name} — ${tool.description}`, ...parameters].join("\n");
    }).join("\n\n");
  } catch (error) {
    if (target !== selected || request !== instructionRequest) return;
    byId("system-prompt").textContent = error.message;
    byId("tool-list").textContent = error.message;
  }
}
for (const control of document.querySelectorAll(".instruction")) {
  control.addEventListener("pointerenter", loadInstructions);
  control.querySelector("button").addEventListener("focus", loadInstructions);
}
function updateClock() {
  const now = new Date();
  const clock = byId("conversation-clock");
  clock.dateTime = now.toISOString();
  clock.textContent = displayTimestamp(now);
}
function usageLink(url, label) {
  const link = document.createElement("a");
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = label;
  return link;
}
const ROUTE_STATES = {
  ready: "ready", active: "in use", waiting_off_peak: "off-peak only", cooling: "cooling down",
  probing: "checking recovery",
  quota_exhausted: "quota used up", quota_low: "quota reserved", balance_low: "balance below reserve",
  auth_failed: "sign-in or key rejected", model_missing: "model unavailable",
  daily_cap: "daily limit reached", unconfigured: "setup needed", disabled: "off",
};
function routeTime(seconds) {
  return new Date(seconds * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
}
function routeLine(route, percent) {
  const parts = [route.label, ROUTE_STATES[route.state] || route.state || "unknown"];
  if (route.remaining_percent != null) parts.push("quota " + percent.format(route.remaining_percent) + "%");
  if (route.balance_cny != null) parts.push("¥" + percent.format(route.balance_cny));
  else if (route.balance_error) parts.push("balance unknown");
  const usage = route.usage_today || {};
  if (usage.calls) parts.push(usage.calls + (usage.calls === 1 ? " call" : " calls") + " today");
  if (usage.tokens) parts.push(percent.format(usage.tokens / 1000) + "k output today");
  const when = route.available_at ?? route.retry_at ?? route.cooldown_until;
  if (!route.eligible && when != null) parts.push("retry " + routeTime(when));
  if (!route.eligible && route.off_peak_at != null) parts.push("off-peak " + routeTime(route.off_peak_at));
  if (route.detail && route.state !== "probing") parts.push(String(route.detail).slice(0, 60));
  return parts.join(" · ");
}
function routeTitle(route, percent) {
  const lines = [route.label + " · " + (ROUTE_STATES[route.state] || route.state || "unknown")];
  for (const window of route.windows || []) {
    lines.push(window.name + " " + (window.remaining_percent == null ? "unknown"
      : percent.format(window.remaining_percent) + "%")
      + (window.reset_at ? " (resets " + new Date(window.reset_at * 1000).toLocaleString() + ")" : "")
      + (window.fresh ? "" : " (stale reading)"));
  }
  if (route.reserve > 0) lines.push("Keep " + percent.format(route.reserve) + "% of the smallest window");
  if (route.reserve_cny > 0) lines.push("Keep at least ¥" + percent.format(route.reserve_cny));
  if (route.daily_cny > 0) lines.push("Daily spend cap ¥" + percent.format(route.daily_cny));
  if (route.daily_calls > 0) lines.push("Daily request cap " + route.daily_calls);
  if (route.daily_tokens > 0) lines.push("Daily output token cap " + route.daily_tokens);
  if (route.detail) lines.push((route.state === "probing" ? "Previous error: " : "") + route.detail);
  return lines.join("\n");
}
async function refreshBalance() {
  const node = byId("account-balance");
  const path = selected;
  try {
    const data = await api("balance?path=" + encodeURIComponent(path));
    if (path !== selected) return;
    node.hidden = !data.supported;
    if (!data.supported) return;
    if (data.provider === "entries") {
      const select = document.createElement("select");
      select.setAttribute("aria-label", "Project model route");
      const automatic = document.createElement("option");
      automatic.value = "";
      const next = "next_route" in data ? data.next_route
        : data.routes.find(route => route.eligible)?.label;
      automatic.textContent = data.manual ? "Auto"
        : next === data.active && next ? "Auto · " + next
        : next ? "Auto · Next: " + next
        : data.routes.length ? "Auto · Waiting for any entry" : "Auto · No providers configured";
      select.append(automatic);
      const percent = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});
      for (const route of data.routes) {
        const item = document.createElement("option");
        item.value = route.label;
        item.textContent = routeLine(route, percent);
        item.title = routeTitle(route, percent);
        select.append(item);
      }
      select.value = data.manual || "";
      select.addEventListener("change", async () => {
        select.disabled = true;
        try {
          await api("routes", {path, route: select.value || null});
        } catch (error) {
          showError(error);
        } finally {
          refreshBalance();
        }
      });
      node.replaceChildren(select);
      if (data.usage_url) node.append(" ", usageLink(data.usage_url, "ChatGPT usage"));
      node.title = "Provider entries, their state and today's spend. Pin one to keep this project on it.";
      return;
    }
    if (data.provider === "chatgpt") {
      const remaining = data.remaining_percent;
      const percent = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
      const label = data.usage_limited ? "ChatGPT usage limit reached"
        : remaining != null ? "ChatGPT weekly remaining " + percent.format(remaining) + "%"
        : data.weekly && !data.weekly.fresh ? "ChatGPT weekly reading expired" : "ChatGPT weekly quota unknown";
      node.replaceChildren(usageLink(data.usage_url, label));
      node.title = "View remaining usage in ChatGPT settings";
      return;
    }
    const balances = data.balances || [];
    const amount = (item, key) => (item.currency === "CNY" ? "¥" : "$") + item[key];
    node.textContent = balances.length ? "Balance " + balances.map(item => amount(item, "total_balance")).join(" · ") : "Balance unavailable";
    node.title = [...balances.map(item => "Granted " + amount(item, "granted_balance") + " · Purchased " +
      amount(item, "topped_up_balance")), data.checked_at && displayTimestamp(new Date(data.checked_at * 1000)),
      data.stale && "Query failed"].filter(Boolean).join("\n");
  } catch { /* The balance indicator is independent of the conversation. */ }
}
const feedbackPanel = byId("feedback-panel");
function renderReview(review) {
  const panel = byId("review-panel");
  if (panel.dataset.id === (review?.id || "")) return;
  panel.dataset.id = review?.id || "";
  panel.hidden = !review;
  panel.open = false;
  const content = byId("review-request");
  if (!review) {
    content.replaceChildren();
    return;
  }
  const link = element("a", "", "Open preview");
  link.href = review.url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  const dismiss = element("button", "", "Dismiss");
  dismiss.type = "button";
  dismiss.addEventListener("click", async () => {
    dismiss.disabled = true;
    try {
      const result = await api("review", { dismiss: review.id });
      renderReview(result.review);
    } catch (error) {
      showError(error);
    } finally {
      dismiss.disabled = false;
    }
  });
  content.replaceChildren(element("strong", "", review.title),
    element("p", "", review.prompt), link, dismiss);
}
feedbackPanel.addEventListener("toggle", async () => {
  if (!feedbackPanel.open) return;
  loadFeedback(false);
});
let feedbackOffset = 0;
let feedbackTotal = 0;
let feedbackLoading = false;
async function loadFeedback(earlier) {
  if (feedbackLoading) return;
  feedbackLoading = true;
  const list = byId("feedback-list");
  const nextOffset = earlier ? feedbackOffset : 0;
  const query = new URLSearchParams({offset: nextOffset, limit: 100});
  try {
    const data = await api("feedback?" + query);
    const page = Array.isArray(data) ? data : data.feedback;
    feedbackTotal = Array.isArray(data) ? data.length : data.total;
    feedbackOffset = (Array.isArray(data) ? 0 : data.offset) + page.length;
    if (!earlier) list.replaceChildren();
    list.querySelector(".feedback-earlier")?.remove();
    const summary = element("div", "feedback-count", feedbackTotal + " feedback notes · showing " +
      (feedbackOffset ? 1 : 0) + "–" + feedbackOffset);
    const oldSummary = list.querySelector(".feedback-count");
    if (oldSummary) oldSummary.replaceWith(summary);
    else list.prepend(summary);
    for (const item of page) {
      const categories = ["tool", "harness", "skill", "prompt"].filter((key) => item[key]);
      const category = item.category || categories.join(", ") || "general";
      const button = element("button", "feedback-item", item.path + " · " + item.name + " · " + category);
      button.title = displayTimestamp(new Date(item.time)) + "\n" + item.content;
      button.type = "button";
      button.addEventListener("click", () => {
        feedbackPanel.open = false;
        choose(item.path, item.index);
      });
      list.append(button);
      if (item.reason) list.append(element("p", "feedback-reason", "Reason: " + item.reason));
    }
    let more = list.querySelector(".feedback-earlier");
    if (feedbackOffset < feedbackTotal) {
      if (!more) {
        more = element("button", "feedback-earlier", "Load earlier feedback");
        more.type = "button";
        more.addEventListener("click", () => loadFeedback(true));
      }
      list.append(more);
    } else {
      more?.remove();
    }
    if (!feedbackTotal) list.append(element("p", "", "No feedback yet"));
  } catch {
    list.replaceChildren(element("p", "", "Could not load feedback"));
  } finally {
    feedbackLoading = false;
  }
}
refreshBalance();
setInterval(refreshBalance, 60_000);
updateClock();
setInterval(() => {
  updateClock();
  updateAgentClocks();
  const now = Date.now();
  for (const timer of cards.querySelectorAll(".process-time")) {
    const display = elapsed(Math.max(0, timer.dataset.due ? Number(timer.dataset.due) - now : now - Number(timer.dataset.started)));
    if (display !== timer.textContent) timer.textContent = display;
  }
}, 1000);
