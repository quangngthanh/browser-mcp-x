// ═══════════════════════════════════════════════════════════
// Browser MCP X — Popup Script
// ═══════════════════════════════════════════════════════════

let isRunning = false;

const ACCESS_HINTS = {
  auto: "AI may use this browser when it picks it.",
  force: "Every agent works only in this browser.",
  block: "AI may not use this browser."
};

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "GET_STATUS" }, (status) => {
    if (!status) return;
    isRunning = status.running;
    updateUI(status);
    const nameInput = document.getElementById("browserName");
    if (nameInput && document.activeElement !== nameInput) nameInput.value = status.browserName || "";
  });
}

refreshStatus();

chrome.runtime.onMessage.addListener((msg) => {
  if (["CLIENT_CONNECTED", "CLIENT_DISCONNECTED", "AI_ACCESS_CHANGED"].includes(msg.type)) {
    setTimeout(refreshStatus, 150);
  }
});

function toggleServer() {
  const type = isRunning ? "STOP_SERVER" : "START_SERVER";
  chrome.runtime.sendMessage({ type }, () => refreshStatus());
}

function setAiAccess(aiAccess) {
  chrome.runtime.sendMessage({ type: "SET_AI_ACCESS", aiAccess }, () => refreshStatus());
}

function saveBrowserName() {
  const input = document.getElementById("browserName");
  const browserName = input.value.trim();
  if (!browserName) {
    refreshStatus();
    return;
  }
  chrome.runtime.sendMessage({ type: "SET_BROWSER_NAME", browserName }, () => {
    if (isRunning) chrome.runtime.sendMessage({ type: "START_SERVER" }, () => refreshStatus());
  });
}

function updateAccessUI(status) {
  const mode = status.aiAccess || "auto";
  document.querySelectorAll("#accessToggle button").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.mode === mode));
  });
  document.getElementById("accessHint").textContent = ACCESS_HINTS[mode] || ACCESS_HINTS.auto;

  const note = document.getElementById("relayNote");
  note.hidden = !status.forcedBy;
  if (status.forcedBy) note.textContent = `Force moved to "${status.forcedBy}". This browser is back to Auto.`;
}

function updateUI(status = {}) {
  const btn = document.getElementById("startBtn");
  const dot = document.getElementById("statusDot");
  const text = document.getElementById("statusText");
  const ws = document.getElementById("wsStatus");

  updateAccessUI(status);

  btn.textContent = isRunning ? "Stop" : "Start";
  btn.className = isRunning ? "btn btn-danger" : "btn btn-primary";
  ws.textContent = isRunning ? "ws://localhost:9274" : "—";
  ws.style.color = isRunning ? "#f472b6" : "#a291b5";

  if (!isRunning) {
    dot.className = "status-dot dot-off";
    text.textContent = "Stopped";
    return;
  }

  const connected = status.relayState === "active" || status.clients > 0;
  dot.className = connected ? "status-dot dot-on" : "status-dot dot-waiting";
  text.textContent = connected ? "Connected" : "Connecting";
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("startBtn").addEventListener("click", toggleServer);
  document.querySelectorAll("#accessToggle button").forEach((btn) => {
    btn.addEventListener("click", () => setAiAccess(btn.dataset.mode));
  });
  const nameInput = document.getElementById("browserName");
  nameInput.addEventListener("change", saveBrowserName);
  nameInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") nameInput.blur();
  });
});
