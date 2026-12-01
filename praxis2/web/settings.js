const settingsDialog = document.getElementById("connection-settings");
const connectionForm = document.getElementById("connection-form");
const settingsResult = document.getElementById("settings-result");
const settingFields = connectionForm.elements;

function showConnectionFields() {
  const kind = settingFields.kind.value;
  document.getElementById("automatic-connection").hidden = kind !== "auto";
  document.getElementById("connection-fields").hidden = kind === "auto";
  document.getElementById("custom-connection").hidden = kind !== "custom";
  settingFields.base_url.disabled = kind !== "custom";
  settingFields.protocol.disabled = kind !== "custom";
  settingFields.reserve.disabled = kind !== "auto";
  document.getElementById("test-connection").hidden = kind === "auto";
}

async function connectionSettings(options, path = "settings") {
  const response = await fetch("/api/" + path, options);
  const config = await response.json();
  if (!response.ok) throw new Error(config.error || "Could not read the connection.");
  return config;
}

function populateConnection(config) {
  for (const field of ["kind", "model", "effort", "base_url", "protocol"]) {
    settingFields[field].value = config[field] || (field === "protocol" ? "chat" : "");
  }
  settingFields.reserve.value = config.reserve ?? 15;
  settingFields.allow_paid.checked = config.allow_paid === true;
  settingFields.token.value = "";
  settingFields.token.placeholder = config.has_token ? "Leave blank to keep saved key" : "";
  document.getElementById("chatgpt-connection").textContent = config.chatgpt_signed_in
    ? "ChatGPT sign-in is stored on this computer."
    : "No ChatGPT sign-in stored.";
  showConnectionFields();
}

async function openConnectionSettings(config) {
  settingsResult.textContent = "";
  settingsDialog.showModal();
  try {
    populateConnection(config || await connectionSettings());
  } catch (error) {
    settingsResult.textContent = error.message;
  }
}

document.getElementById("open-settings").addEventListener("click", () => openConnectionSettings());
document.getElementById("close-settings").addEventListener("click", () => settingsDialog.close());
settingsDialog.addEventListener("close", () => { settingFields.token.value = ""; });
settingFields.kind.addEventListener("change", () => {
  for (const field of ["model", "effort", "base_url", "token"]) settingFields[field].value = "";
  settingFields.token.placeholder = "";
  showConnectionFields();
});
function connectionBody() {
  const values = Object.fromEntries(new FormData(connectionForm));
  values.allow_paid = settingFields.allow_paid.checked;
  return values;
}

connectionForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = connectionForm.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const config = await connectionSettings({
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(connectionBody()),
    });
    populateConnection(config);
    settingsResult.textContent = "Saved. Stop and reopen Praxis2 to use this connection.";
  } catch (error) {
    settingsResult.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

document.getElementById("chatgpt-login").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await fetch("/api/chatgpt-login", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: "{}",
    });
    settingsResult.textContent = "Continue in your browser and return here.";
    while (settingsDialog.open) {
      await new Promise(resolve => setTimeout(resolve, 2000));
      const config = await connectionSettings();
      if (config.login_status === "pending") continue;
      document.getElementById("chatgpt-connection").textContent = config.chatgpt_signed_in
        ? "ChatGPT sign-in is stored on this computer." : "No ChatGPT sign-in stored.";
      settingsResult.textContent = config.login_status === "connected"
        ? "ChatGPT connected." : "Sign-in could not finish. You can try again or use praxis2 chatgpt-login.";
      break;
    }
  } catch (error) {
    settingsResult.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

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
    settingsResult.textContent = "Praxis2 stopped. Open it again to continue.";
  } catch (error) {
    settingsResult.textContent = error.message;
  }
});

document.getElementById("test-connection").addEventListener("click", async (event) => {
  if (!connectionForm.reportValidity()) return;
  if (!confirm("Send a small test request? It may use quota or incur a charge.")) return;
  const button = event.currentTarget;
  button.disabled = true;
  settingsResult.textContent = "Testing a tool call…";
  try {
    await connectionSettings({
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(connectionBody()),
    }, "test-connection");
    settingsResult.textContent = "Connection and tool call verified. Save to use this model.";
  } catch (error) {
    settingsResult.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

connectionSettings().then(config => {
  if (!config.setup_needed || sessionStorage.getItem("setup-shown") || settingsDialog.open) return;
  sessionStorage.setItem("setup-shown", "yes");
  openConnectionSettings(config);
}).catch(() => {});
