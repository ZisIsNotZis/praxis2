const settingsDialog = document.getElementById("connection-settings");
const connectionForm = document.getElementById("connection-form");
const settingsResult = document.getElementById("settings-result");
const entryList = document.getElementById("entry-list");
const entryKind = document.getElementById("entry-kind");

const TYPE_NAMES = {
  chatgpt: "ChatGPT",
  volcengine: "Volcengine Coding Plan",
  deepseek: "DeepSeek API",
  custom: "Custom server",
};
let settings = {entries: [], pi_entries: [], defaults: {}};
let loginPoll = null;

async function connectionSettings(options, path = "settings") {
  const response = await fetch("/api/" + path, options);
  const config = await response.json();
  if (!response.ok) throw new Error(config.error || "Could not read the provider entries.");
  return config;
}

function settingsBody(entries = collect()) {
  return {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({entries})};
}

function note(text) {
  settingsResult.textContent = text;
}

function node(tag, props = {}, ...children) {
  const element = document.createElement(tag);
  Object.assign(element, props);
  element.append(...children.filter(child => child != null));
  return element;
}

function labelled(text, input) {
  return node("label", {}, text, input);
}

function numberInput(name, value, {min = 0, step = 1, max} = {}) {
  const input = node("input", {name, type: "number", value: value ?? "", min, step});
  if (max != null) input.max = max;
  return input;
}

function card(type, entry = {}) {
  const element = node("div", {className: "entry-card"});
  element.dataset.type = type;
  element.dataset.id = entry.id || "";

  const enabled = node("input", {name: "enabled", type: "checkbox", checked: entry.enabled !== false});
  const label = node("input", {name: "label", type: "text", value: entry.label || ""});
  label.setAttribute("aria-label", "Entry name");
  const spacer = node("span", {className: "entry-index"});
  const actions = node("span", {className: "entry-buttons"},
    node("button", {type: "button", textContent: "↑", title: "Move up"}),
    node("button", {type: "button", textContent: "↓", title: "Move down"}),
    node("button", {type: "button", textContent: "⧉", title: "Duplicate"}),
    node("button", {type: "button", textContent: "✕", title: "Remove"}));
  actions.children[0].dataset.act = "up";
  actions.children[1].dataset.act = "down";
  actions.children[2].dataset.act = "copy";
  actions.children[3].dataset.act = "remove";
  element.append(node("div", {className: "entry-head"},
    spacer, enabled, node("strong", {className: "entry-type", textContent: TYPE_NAMES[type]}), label, actions));

  const body = node("div", {className: "entry-body"});
  const status = node("p", {className: "entry-status"});
  body.append(status);
  if (type === "chatgpt") {
    if (entry.signed_in) {
      status.textContent = entry.email ? `Signed in as ${entry.email}.` : "Signed in.";
      body.append(node("button", {type: "button", className: "entry-login", textContent: "Sign in again"}));
    } else {
      status.textContent = "Not signed in.";
      body.append(node("button", {type: "button", className: "entry-login", textContent: "Sign in to ChatGPT"}));
    }
  } else if (type === "volcengine") {
    const options = [...settings.pi_entries];
    if (entry.pi_entry && !options.includes(entry.pi_entry)) options.push(entry.pi_entry);
    const select = node("select", {name: "pi_entry"},
      ...(options.length ? [] : [node("option", {value: "", textContent: "No Coding Plan sign-in found"})]),
      ...options.map(value => node("option", {value, textContent: value})));
    select.value = entry.pi_entry || options[0] || "";
    body.append(labelled("Coding Plan sign-in", select));
  } else {
    const token = node("input", {name: "token", type: "password", value: "", autocomplete: "off"});
    token.placeholder = entry.has_token ? "Leave blank to keep the saved key" : "";
    if (type === "custom") {
      const protocol = node("select", {name: "protocol"},
        node("option", {value: "chat", textContent: "Chat Completions"}),
        node("option", {value: "responses", textContent: "Responses"}));
      protocol.value = entry.protocol || "chat";
      const base = node("input", {name: "base_url", type: "url", value: entry.base_url || ""});
      base.placeholder = "http://127.0.0.1:8080/v1";
      body.append(labelled("Protocol", protocol), labelled("Base URL", base),
        labelled("Model", node("input", {name: "model", type: "text", value: entry.model || ""})),
        labelled("Reasoning effort", node("input", {name: "effort", type: "text",
          value: entry.effort || "", placeholder: "Provider default"})));
    }
    body.append(labelled("API key", token));
    if (type === "deepseek") {
      const offPeak = node("input", {name: "off_peak_only", type: "checkbox",
        checked: entry.off_peak_only !== false});
      const wrapper = node("label", {className: "settings-checkbox"}, offPeak,
        "Use off-peak prices only (wait during peak hours)");
      body.append(wrapper);
    }
    status.textContent = entry.has_token ? "Key saved." : "No key saved yet.";
  }

  const defaults = (settings.defaults || {})[type] || {};
  if (type !== "custom") {
    const model = node("input", {name: "model", type: "text",
      value: entry.model || defaults.model || ""});
    const effort = node("input", {name: "effort", type: "text",
      value: entry.effort || defaults.effort || ""});
    body.append(labelled("Model", model), labelled("Reasoning effort", effort));
  }

  const limits = node("details", {className: "entry-limits"},
    node("summary", {textContent: "Limits"}),
    node("div", {className: "limits-body"}));
  const limitBody = limits.lastElementChild;
  if (type === "chatgpt" || type === "volcengine") {
    limitBody.append(labelled("Keep this share of the smallest quota window (%)",
      numberInput("reserve_percent", entry.reserve_percent ?? (type === "chatgpt" ? 15 : 0), {max: 100})));
  }
  if (type === "deepseek" || type === "custom") {
    limitBody.append(labelled("Keep at least this balance (CNY)",
      numberInput("reserve_cny", entry.reserve_cny ?? 0, {step: 0.01})));
  }
  if (type === "custom") {
    limitBody.append(labelled("Load balancing group", node("input", {name: "balance_group", type: "text", value: entry.balance_group || ""})),
      labelled("Use the endpoint’s llama.cpp tokenizer", node("input", {name: "llama_cpp_tokenizer", type: "checkbox", checked: Boolean(entry.llama_cpp_tokenizer)})));
  }
  if (type === "deepseek") {
    limitBody.append(labelled("Stop after this much spending today (CNY)",
      numberInput("daily_cny", entry.daily_cny ?? 0, {step: 0.01})));
  }
  limitBody.append(
    labelled("Maximum requests per day (0 = no limit)", numberInput("daily_calls", entry.daily_calls ?? 0)),
    labelled("Maximum output tokens per day (0 = no limit)", numberInput("daily_tokens", entry.daily_tokens ?? 0, {step: 1000})));

  const test = node("button", {type: "button", className: "entry-test", textContent: "Test"});
  element.append(body, limits, node("div", {className: "entry-foot"}, test));
  return element;
}

function readCard(element) {
  const value = name => element.querySelector(`[name="${name}"]`);
  const number = name => {
    const raw = value(name)?.value;
    return raw === "" || raw == null ? 0 : Number(raw);
  };
  const entry = {
    id: element.dataset.id || undefined,
    type: element.dataset.type,
    enabled: value("enabled").checked,
    label: value("label").value.trim(),
    daily_calls: Math.trunc(number("daily_calls")),
    daily_tokens: Math.trunc(number("daily_tokens")),
  };
  if (value("reserve_percent")) entry.reserve_percent = Math.trunc(number("reserve_percent"));
  if (value("reserve_cny")) entry.reserve_cny = number("reserve_cny");
  if (value("daily_cny")) entry.daily_cny = number("daily_cny");
  if (value("pi_entry")) entry.pi_entry = value("pi_entry").value;
  if (value("token")) entry.token = value("token").value;
  if (value("off_peak_only")) entry.off_peak_only = value("off_peak_only").checked;
  if (value("base_url")) entry.base_url = value("base_url").value.trim();
  if (value("model")) entry.model = value("model").value.trim();
  if (value("effort")) entry.effort = value("effort").value.trim();
  if (value("protocol")) entry.protocol = value("protocol").value;
  if (value("balance_group")) entry.balance_group = value("balance_group").value.trim();
  if (value("llama_cpp_tokenizer")) entry.llama_cpp_tokenizer = value("llama_cpp_tokenizer").checked;
  return entry;
}

function entryCards() {
  return [...entryList.querySelectorAll(":scope > .entry-card")];
}

function collect() {
  return entryCards().map(readCard);
}

function renumber() {
  const list = entryCards();
  list.forEach((element, index) => {
    element.querySelector(".entry-index").textContent = String(index + 1);
    element.querySelector('[data-act="up"]').disabled = index === 0;
    element.querySelector('[data-act="down"]').disabled = index === list.length - 1;
  });
}

function render(config = settings) {
  settings = {...settings, ...config};
  const kept = entryList.contains(document.activeElement) ? document.activeElement.name : null;
  const limit = entryList.scrollTop;
  entryList.replaceChildren(...(settings.entries.length
    ? settings.entries.map(entry => card(entry.type, entry))
    : [Object.assign(document.createElement("p"),
        {className: "entry-empty", textContent: "No provider yet. Add one below."})]));
  renumber();
  entryList.scrollTop = limit;
  if (kept) entryList.querySelector(`[name="${kept}"]`)?.focus();
}

entryList.addEventListener("click", event => {
  const button = event.target.closest("button");
  const element = event.target.closest(".entry-card");
  if (!button || !element) return;
  if (button.classList.contains("entry-login")) {
    login(element);
    return;
  }
  if (button.classList.contains("entry-test")) {
    testEntry(element);
    return;
  }
  const act = button.dataset.act;
  if (act === "remove") element.remove();
  if (act === "copy") {
    const clone = card(element.dataset.type, {...readCard(element), id: undefined, has_token: false,
      signed_in: false, email: null});
    clone.dataset.id = "";
    element.after(clone);
  }
  if (act === "up" && element.previousElementSibling) element.previousElementSibling.before(element);
  if (act === "down" && element.nextElementSibling) element.nextElementSibling.after(element);
  renumber();
});

entryKind.addEventListener("change", () => {
  document.getElementById("add-entry").textContent = "Add " + TYPE_NAMES[entryKind.value];
});

document.getElementById("add-entry").addEventListener("click", () => {
  const type = entryKind.value;
  const entry = {type, enabled: true, label: TYPE_NAMES[type], reserve_percent: type === "chatgpt" ? 15 : 0,
    off_peak_only: type === "deepseek", protocol: "chat"};
  if (type === "volcengine" && settings.pi_entries.length) entry.pi_entry = settings.pi_entries[0];
  entryList.querySelector(".entry-empty")?.remove();
  entryList.append(card(type, entry));
  renumber();
  entryList.lastElementChild.querySelector('[name="label"]').focus();
  note("Save to activate the new entry.");
});

async function login(element) {
  if (!element.dataset.id) {
    note("Save this entry first, then sign in.");
    return;
  }
  const button = element.querySelector(".entry-login");
  button.disabled = true;
  try {
    const response = await fetch("/api/chatgpt-login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({entry: element.dataset.id}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Could not start ChatGPT sign-in.");
    note("Finish signing in through the browser, then return here.");
    clearInterval(loginPoll);
    loginPoll = setInterval(async () => {
      try {
        const config = await connectionSettings();
        const updated = config.entries.find(entry => entry.id === element.dataset.id);
        if (updated?.signed_in) {
          clearInterval(loginPoll);
          render(config);
          note(`Signed in${updated.email ? " as " + updated.email : ""}.`);
        } else if (config.login_status && config.login_status !== "pending") {
          clearInterval(loginPoll);
          note(config.login_status === "connected" ? "ChatGPT connected." : "Sign-in did not finish. Try again.");
        }
      } catch { /* keep polling while the browser window is open */ }
    }, 2000);
  } catch (error) {
    note(error.message);
  } finally {
    button.disabled = false;
  }
}

async function testEntry(element) {
  const button = element.querySelector(".entry-test");
  if (!element.reportValidity()) return;
  button.disabled = true;
  note("Sending a small test request…");
  try {
    await connectionSettings({method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({entry: readCard(element)})}, "test-connection");
    note("Connection and tool call verified.");
  } catch (error) {
    note(error.message);
  } finally {
    button.disabled = false;
  }
}

connectionForm.addEventListener("submit", async event => {
  event.preventDefault();
  const button = connectionForm.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const config = await connectionSettings(settingsBody());
    render(config);
    note("Saved. New entries apply immediately.");
  } catch (error) {
    note(error.message);
  } finally {
    button.disabled = false;
  }
});

document.getElementById("open-settings").addEventListener("click", () => openConnectionSettings());
document.getElementById("close-settings").addEventListener("click", () => settingsDialog.close());
settingsDialog.addEventListener("close", () => {
  clearInterval(loginPoll);
  loginPoll = null;
});

async function openConnectionSettings() {
  note("");
  settingsDialog.showModal();
  try {
    const config = await connectionSettings();
    settings = {entries: config.entries, pi_entries: config.pi_entries || [],
      defaults: config.defaults || {}};
    render(settings);
    entryKind.dispatchEvent(new Event("change"));
  } catch (error) {
    note(error.message);
  }
}

document.getElementById("stop-workbench").addEventListener("click", async () => {
  if (!confirm("Stop Praxis2? You can start it again to return to this workspace.")) return;
  try {
    const overview = await (await fetch("/api/status")).json();
    const response = await fetch("/api/stop", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({root: overview.workspace, drain_seconds: 30}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    note("Praxis2 stopped. Open it again to continue.");
  } catch (error) {
    note(error.message);
  }
});

connectionSettings().then(config => {
  settings = {entries: config.entries, pi_entries: config.pi_entries || []};
  if (!config.setup_needed || sessionStorage.getItem("setup-shown") || settingsDialog.open) return;
  sessionStorage.setItem("setup-shown", "yes");
  openConnectionSettings();
}).catch(() => {});
