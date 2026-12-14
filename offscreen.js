// ═══════════════════════════════════════════════════════════
// Browser MCP X — Offscreen Document
// Connects TO the relay (relay.py) via WebSocket as a client
// Relay runs at ws://localhost:9274
// ═══════════════════════════════════════════════════════════

let ws = null;
// Use explicit IPv4 loopback. Some Chrome/offscreen contexts resolve
// localhost inconsistently (IPv6 ::1 vs 127.0.0.1), while relay.py
// binds to 127.0.0.1.
const RELAY_WS_URL = "ws://127.0.0.1:9274";
const RECONNECT_MS = 3000;
const AI_ACCESS_MODES = ["auto", "force", "block"];

let config = null;
let wantConnected = false;
let reconnectTimer = null;

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "START_MCP_SERVER") {
    const renamed = config && config.name !== msg.browserName;
    config = { id: msg.instanceId, name: msg.browserName, mode: normalizeMode(msg.aiAccess), forceAt: msg.forceAt || 0 };
    wantConnected = true;
    if (renamed && ws?.readyState === WebSocket.OPEN) {
      reconnectNow();
    } else {
      connectToRelay();
    }
    sendResponse({ ok: true });
    return false;
  }

  if (msg.type === "APPLY_AI_ACCESS") {
    if (config) Object.assign(config, { mode: normalizeMode(msg.aiAccess), forceAt: msg.forceAt || 0 });
    if (ws?.readyState === WebSocket.OPEN) sendAiAccess(ws);
    sendResponse({ ok: true });
    return false;
  }

  if (msg.type === "STOP_MCP_SERVER") {
    wantConnected = false;
    clearTimeout(reconnectTimer);
    if (ws) { ws.close(); ws = null; }
    sendResponse({ ok: true });
    return false;
  }
});

chrome.runtime.sendMessage({ type: "OFFSCREEN_READY" }).catch(() => {});

function normalizeMode(mode) {
  return AI_ACCESS_MODES.includes(mode) ? mode : "auto";
}

function sendAiAccess(socket) {
  socket.send(JSON.stringify({
    jsonrpc: "2.0",
    method: "notifications/set_ai_access",
    params: { mode: config.mode, forceAt: config.forceAt }
  }));
}

function reconnectNow() {
  clearTimeout(reconnectTimer);
  if (ws) {
    ws.onclose = null;
    ws.close();
    ws = null;
  }
  connectToRelay();
}

function scheduleReconnect(delay = RECONNECT_MS) {
  clearTimeout(reconnectTimer);
  if (wantConnected) reconnectTimer = setTimeout(connectToRelay, delay);
}

function connectToRelay() {
  if (!wantConnected || !config) return;
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;

  const sent = { mode: config.mode, forceAt: config.forceAt };
  const params = new URLSearchParams({ id: config.id, name: config.name, mode: sent.mode, forceAt: String(sent.forceAt) });

  try {
    const socket = new WebSocket(`${RELAY_WS_URL}/?${params}`);
    ws = socket;
    socket.onmessage = async (event) => {
      try {
        const msg = JSON.parse(event.data);
        if (msg.method === "notifications/relay_accepted") {
          if (config.mode !== sent.mode || config.forceAt !== sent.forceAt) sendAiAccess(socket);
          chrome.runtime.sendMessage({ type: "CLIENT_CONNECTED", clientId: "extension" });
          return;
        }
        if (msg.method === "notifications/ai_access") {
          Object.assign(config, { mode: normalizeMode(msg.params?.mode), forceAt: 0 });
          chrome.runtime.sendMessage({ type: "AI_ACCESS_CHANGED", aiAccess: config.mode, forcedBy: msg.params?.forcedBy || null });
          return;
        }
        chrome.runtime.sendMessage({ type: "MCP_REQUEST", data: msg }, (response) => {
          if (chrome.runtime.lastError) {
            console.error("[Browser MCP X] sendMessage callback error:", chrome.runtime.lastError.message);
            return;
          }
          if (response && socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify(response));
          }
        });
      } catch (e) {
        console.error("[Browser MCP X] Parse error:", e);
      }
    };

    socket.onclose = (event) => {
      if (ws === socket) ws = null;
      chrome.runtime.sendMessage({ type: "CLIENT_DISCONNECTED", clientId: "extension" });
      scheduleReconnect();
    };

    socket.onerror = () => {};
  } catch (e) {
    console.error("[Browser MCP X] Connection failed:", e);
    scheduleReconnect();
  }
}
