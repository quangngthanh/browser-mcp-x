#!/usr/bin/env python3
# ═══════════════════════════════════════════════════════════
# Browser MCP X Relay — Zero-dependency MCP bridge
# Run: python3 relay.py
# Connects AI agents (Claude, Cursor, etc.) via stdio to
# the Browser MCP X Chrome extension via WebSocket.
#
# No npm. No node. No pip. Just python3 (pre-installed on
# macOS/Linux, tiny download on Windows).
# ═══════════════════════════════════════════════════════════

import json
import sys
import threading
import time
import socket
import struct
import hashlib
import base64
import queue
import itertools
import os
import uuid
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

# Force UTF-8 stdio. On Windows the default is the locale codepage
# (cp1252/cp1258/...), which corrupts multibyte input like Vietnamese
# text (e.g. "Tiếp tục") sent by the MCP client over stdin.
try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass  # Python < 3.7 has no TextIOWrapper.reconfigure

CP1252_MAP = {
    0x20AC: 0x80, 0x201A: 0x82, 0x0192: 0x83, 0x201E: 0x84, 0x2026: 0x85,
    0x2020: 0x86, 0x2021: 0x87, 0x02C6: 0x88, 0x2030: 0x89, 0x0160: 0x8A,
    0x2039: 0x8B, 0x0152: 0x8C, 0x017D: 0x8E, 0x2018: 0x91, 0x2019: 0x92,
    0x201C: 0x93, 0x201D: 0x94, 0x2022: 0x95, 0x2013: 0x96, 0x2014: 0x97,
    0x02DC: 0x98, 0x2122: 0x99, 0x0161: 0x9A, 0x203A: 0x9B, 0x0153: 0x9C,
    0x017E: 0x9E, 0x0178: 0x9F
}

def fix_mojibake(s: str) -> str:
    if not isinstance(s, str) or not s:
        return s
    try:
        raw_bytes = bytearray()
        has_mojibake = False
        for ch in s:
            code = ord(ch)
            if code in CP1252_MAP:
                raw_bytes.append(CP1252_MAP[code])
                has_mojibake = True
            elif code <= 0xFF:
                raw_bytes.append(code)
                if code >= 0x80:
                    has_mojibake = True
            else:
                return s
        if not has_mojibake:
            return s
        return raw_bytes.decode("utf-8")
    except Exception:
        return s

def fix_args_mojibake(obj):
    if isinstance(obj, str):
        return fix_mojibake(obj)
    if isinstance(obj, dict):
        return {k: fix_args_mojibake(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [fix_args_mojibake(x) for x in obj]
    return obj

MCP_PORT = 9275
WS_PORT = 9274  # WebSocket port for extension connection
VERSION = "0.5.0"
AI_ACCESS_MODES = ("auto", "force", "block")
_connection_order = itertools.count(1)
_instance_orders = {}

# ─── WebSocket Server (hand-rolled, zero deps) ───

class WebSocketFrame:
    @staticmethod
    def encode(data: str) -> bytes:
        """Encode a server-to-browser WebSocket text frame.

        Per RFC 6455, client-to-server frames MUST be masked, but
        server-to-client frames MUST NOT be masked. Browser clients close the
        connection with a protocol error if the server masks outbound frames.
        """
        payload = data.encode("utf-8")
        payload_len = len(payload)
        if payload_len < 126:
            header = bytes([0x81, payload_len])
        elif payload_len < 65536:
            header = bytes([0x81, 126]) + struct.pack(">H", payload_len)
        else:
            header = bytes([0x81, 127]) + struct.pack(">Q", payload_len)
        return header + payload

    @staticmethod
    def encode_close(code: int, reason: str = "") -> bytes:
        reason_bytes = reason.encode("utf-8")[:120].decode("utf-8", errors="ignore").encode("utf-8")
        payload = struct.pack(">H", code) + reason_bytes
        return bytes([0x88, len(payload)]) + payload

    @staticmethod
    def decode(data: bytes) -> str:
        if len(data) < 6:
            return ""
        payload_len = data[1] & 0x7F
        offset = 2
        if payload_len == 126:
            payload_len = struct.unpack(">H", data[2:4])[0]
            offset = 4
        elif payload_len == 127:
            payload_len = struct.unpack(">Q", data[2:10])[0]
            offset = 10
        if len(data) < offset + 4 + payload_len:
            return ""
        mask = data[offset:offset + 4]
        offset += 4
        payload = bytearray(data[offset:offset + payload_len])
        for i in range(len(payload)):
            payload[i] ^= mask[i % 4]
        return payload.decode("utf-8")


class ExtensionClient:
    def __init__(self, conn, addr, instance_id: str = "", name: str = "", mode: str = "auto"):
        self.conn = conn
        self.addr = addr
        self.instance_id = instance_id or uuid.uuid4().hex
        self.name = name or "Unnamed browser"
        self.mode = mode if mode in AI_ACCESS_MODES else "auto"
        self.order = _instance_orders.setdefault(self.instance_id, next(_connection_order))
        self.alive = True
        self._buf = b""
        self._send_lock = threading.Lock()

    def _read_bytes(self, n: int) -> bytes:
        """Read exactly n bytes, accumulating across TCP packets."""
        while len(self._buf) < n:
            chunk = self.conn.recv(65536)
            if not chunk:
                self.alive = False
                raise ConnectionError("Connection closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def send(self, data: str) -> bool:
        try:
            with self._send_lock:
                self.conn.sendall(WebSocketFrame.encode(data))
            return True
        except Exception:
            self.alive = False
            return False

    def _read_frame(self):
        """Read one WebSocket frame, returning (fin, opcode, payload_bytes)."""
        header = self._read_bytes(2)
        fin = (header[0] & 0x80) != 0
        opcode = header[0] & 0x0F
        masked = (header[1] & 0x80) != 0
        payload_len = header[1] & 0x7F

        if payload_len == 126:
            payload_len = struct.unpack(">H", self._read_bytes(2))[0]
        elif payload_len == 127:
            payload_len = struct.unpack(">Q", self._read_bytes(8))[0]

        mask_key = self._read_bytes(4) if masked else b""
        payload = bytearray(self._read_bytes(payload_len))

        if masked:
            for i in range(len(payload)):
                payload[i] ^= mask_key[i % 4]

        return fin, opcode, bytes(payload)

    def recv(self) -> str:
        """Read one complete WebSocket message, reassembling fragmented
        frames (large messages are commonly split across multiple frames
        with opcode 0x0 continuation frames and FIN=0 until the last one)."""
        try:
            fin, opcode, payload = self._read_frame()

            if opcode == 0x8:  # close frame
                self.alive = False
                return ""
            if opcode == 0x9:  # ping -> pong
                self.conn.sendall(bytes([0x8A, 0]))
                return ""
            if opcode == 0xA:  # pong
                return ""

            chunks = [payload]
            while not fin:
                frag_fin, frag_opcode, frag_payload = self._read_frame()
                if frag_opcode == 0x8:
                    self.alive = False
                    return ""
                chunks.append(frag_payload)
                fin = frag_fin

            return b"".join(chunks).decode("utf-8")
        except Exception:
            self.alive = False
            return ""

    def close(self, code: int = None, reason: str = ""):
        self.alive = False
        if code is not None:
            try:
                with self._send_lock:
                    self.conn.sendall(WebSocketFrame.encode_close(code, reason))
                # Give the browser time to read the close frame so it sees our
                # close code instead of an abnormal 1006 disconnect.
                threading.Timer(1.0, self._close_socket).start()
                return
            except Exception:
                pass
        self._close_socket()

    def _close_socket(self):
        try:
            self.conn.close()
        except Exception:
            pass


clients = {}
extension_lock = threading.Lock()
pending_responses = {}
pending_lock = threading.Lock()
_internal_ids = itertools.count(1)
SESSION_HEADER = "X-BrowserMCPX-Session"
LOCAL_SESSION_ID = os.environ.get("BROWSER_MCP_X_SESSION") or uuid.uuid4().hex
last_browser_by_session = {}
session_browser = {}
force_owner = None


class RoutingError(Exception):
    pass


def live_clients() -> list:
    """Caller holds extension_lock."""
    return sorted((c for c in clients.values() if c.alive), key=lambda c: c.order)


def browser_labels(live: list) -> dict:
    counts = {}
    for c in live:
        counts[c.name.lower()] = counts.get(c.name.lower(), 0) + 1
    return {c.instance_id: c.name if counts[c.name.lower()] == 1 else f"{c.name} ({c.instance_id[:6]})" for c in live}


def match_browser(requested: str, live: list, labels: dict):
    key = requested.strip().lower()
    for c in live:
        if key in (c.instance_id.lower(), labels[c.instance_id].lower()):
            return c
    by_name = [c for c in live if c.name.lower() == key]
    if len(by_name) > 1:
        raise RoutingError(f"Several browsers are named '{requested}': "
                           + ", ".join(f"'{labels[c.instance_id]}'" for c in by_name) + ". Use one of these labels.")
    return by_name[0] if by_name else None


def describe_available(live: list, labels: dict) -> str:
    usable = [f"'{labels[c.instance_id]}'" for c in live if c.mode != "block"]
    return "Available: " + (", ".join(usable) if usable else "none (all blocked by the user)") + "."


def resolve_browser(session_id: str, requested: str = None) -> "ExtensionClient":
    """Pick the browser for a call: explicit browser arg, else forced, else session default, else first usable."""
    with extension_lock:
        live = live_clients()
        if not live:
            raise RoutingError("Browser extension not connected. Open Browser MCP X and click Start.")
        labels = browser_labels(live)
        forced = next((c for c in live if c.mode == "force"), None)

        if requested:
            target = match_browser(requested, live, labels)
            if not target:
                raise RoutingError(f"Browser '{requested}' is not connected. {describe_available(live, labels)}")
        else:
            if forced:
                return forced
            selected_id = session_browser.get(session_id)
            if selected_id:
                target = next((c for c in live if c.instance_id == selected_id), None)
                if not target:
                    raise RoutingError("The browser selected for this session is no longer connected. "
                                       f"Call select_browser again. {describe_available(live, labels)}")
            else:
                target = next((c for c in live if c.mode != "block"), None)
                if not target:
                    raise RoutingError("All connected browsers are blocked by the user in the Browser MCP X popup.")

        if forced and target is not forced:
            raise RoutingError(f"Browser '{labels[target.instance_id]}' is not available: the user forced "
                               f"'{labels[forced.instance_id]}' in the popup. Use browser=\"{labels[forced.instance_id]}\" "
                               "or ask the user to change it.")
        if target.mode == "block":
            raise RoutingError(f"Browser '{labels[target.instance_id]}' is blocked by the user in the popup. "
                               f"{describe_available(live, labels)}")
        return target


def set_client_mode(client: "ExtensionClient", mode: str, force_at: float = 0) -> list:
    """Caller holds extension_lock. Returns (client, forced_by) pairs that must drop back to Auto.

    The most recent Force wins, so a browser that was forced, went offline and
    missed a later Force elsewhere is demoted when it reconnects.
    """
    global force_owner
    if mode != "force":
        client.mode = mode
        if force_owner and force_owner["id"] == client.instance_id:
            force_owner = None
        return []
    if force_owner and force_owner["id"] != client.instance_id and force_owner["at"] > force_at:
        client.mode = "auto"
        return [(client, force_owner["name"])]
    client.mode = "force"
    force_owner = {"id": client.instance_id, "at": force_at, "name": client.name}
    demoted = [c for c in clients.values() if c is not client and c.mode == "force"]
    for c in demoted:
        c.mode = "auto"
    return [(c, client.name) for c in demoted]


def notify_demoted(demoted: list):
    for c, forced_by in demoted:
        print(f"[Browser MCP X] '{c.name}' set back to Auto: Force is on '{forced_by}'", file=sys.stderr)
        c.send(json.dumps({"jsonrpc": "2.0", "method": "notifications/ai_access",
                           "params": {"mode": "auto", "forcedBy": forced_by}}))


def handle_extension_connection(conn, addr):
    print(f"[Browser MCP X] Extension connected from {addr}", file=sys.stderr)

    # Send MCP initialize to verify connection
    init_msg = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"clientInfo": {"name": "browser-mcp-relay", "version": VERSION}}
    })

    # Read the WebSocket handshake first (until end of HTTP headers)
    try:
        raw = b""
        while b"\r\n\r\n" not in raw and len(raw) < 16384:
            chunk = conn.recv(4096)
            if not chunk:
                break
            raw += chunk
        handshake_data = raw.decode("utf-8", errors="replace")
        request_line = handshake_data.split("\r\n", 1)[0].split(" ")
        query = parse_qs(urlparse(request_line[1]).query) if len(request_line) > 1 else {}
        instance_id = (query.get("id") or [""])[0]
        browser_name = (query.get("name") or [""])[0][:60]
        mode = (query.get("mode") or ["auto"])[0]
        try:
            force_at = float((query.get("forceAt") or ["0"])[0])
        except ValueError:
            force_at = 0
        headers = {}
        for line in handshake_data.split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        # A web page can open ws://127.0.0.1 too; only the extension may connect.
        origin = headers.get("origin")
        if origin is not None and not origin.startswith("chrome-extension://"):
            print(f"[Browser MCP X] Rejected WebSocket from origin {origin}", file=sys.stderr)
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            conn.close()
            return
        key = headers.get("sec-websocket-key")
        if not key:
            conn.close()
            return
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        )
        conn.sendall(response.encode())
    except Exception as e:
        print(f"[Browser MCP X] Handshake error: {e}", file=sys.stderr)
        conn.close()
        return

    client = ExtensionClient(conn, addr, instance_id, browser_name, mode)
    with extension_lock:
        replaced = clients.get(client.instance_id)
        clients[client.instance_id] = client
        demoted = set_client_mode(client, client.mode, force_at)
        client.send(json.dumps({"jsonrpc": "2.0", "method": "notifications/relay_accepted"}))
    if replaced:
        replaced.close()
    notify_demoted(demoted)
    print(f"[Browser MCP X] Browser connected: '{client.name}' (AI access: {client.mode})", file=sys.stderr)

    # Listen for responses from extension. If an HTTP /mcp request is waiting
    # for this JSON-RPC id, deliver it there; otherwise forward to stdout for
    # classic stdio MCP clients.
    while client.alive:
        msg = client.recv()
        if msg:
            try:
                parsed = json.loads(msg)
                msg_id = parsed.get("id")
                if msg_id is not None:
                    with pending_lock:
                        pending = pending_responses.get(msg_id)
                    if pending:
                        pending.put(parsed)
                    else:
                        print(f"[Browser MCP X] Dropping late response {msg_id}", file=sys.stderr)
                    continue
                if "method" not in parsed:
                    continue
                if parsed["method"] == "notifications/set_ai_access":
                    params = parsed.get("params") or {}
                    new_mode = params.get("mode")
                    if new_mode in AI_ACCESS_MODES:
                        try:
                            at = float(params.get("forceAt") or 0)
                        except (TypeError, ValueError):
                            at = 0
                        with extension_lock:
                            demoted = set_client_mode(client, new_mode, at)
                        notify_demoted(demoted)
                        print(f"[Browser MCP X] '{client.name}' AI access: {new_mode}", file=sys.stderr)
                    continue
                sys.stdout.write(json.dumps(parsed, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            except Exception:
                pass

    print(f"[Browser MCP X] Browser disconnected: '{client.name}'", file=sys.stderr)
    with extension_lock:
        if clients.get(client.instance_id) is client:
            del clients[client.instance_id]


def try_bind_ws_server():
    """Try to exclusively bind the WebSocket port. Returns socket or None.
    No SO_REUSEADDR — the bind result is the distributed mutex between relay instances.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", WS_PORT))
        server.listen(5)
        return server
    except OSError:
        server.close()
        return None


def run_ws_server(server: socket.socket):
    print(f"[Browser MCP X] WebSocket server listening on port {WS_PORT}", file=sys.stderr)
    print(f"[Browser MCP X] Waiting for Chrome extension to connect...", file=sys.stderr)
    while True:
        conn, addr = server.accept()
        threading.Thread(target=handle_extension_connection, args=(conn, addr), daemon=True).start()


# ─── stdio MCP handler ───

TOOLS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools.json")


def load_tools_file():
    """tools.json next to relay.py is the shared source of truth with the extension."""
    try:
        with open(TOOLS_FILE, encoding="utf-8") as f:
            tools = json.load(f)
        return tools if isinstance(tools, list) and tools else None
    except Exception:
        return None


def is_extension_connected() -> bool:
    with extension_lock:
        return bool(live_clients())


def wait_for_extension(timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if is_extension_connected():
            return True
        time.sleep(0.2)
    return False


def text_result(text: str, is_error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def annotate_browser_switch(resp: dict, session_id: str, client: "ExtensionClient") -> dict:
    previous = last_browser_by_session.get(session_id)
    last_browser_by_session[session_id] = (client.instance_id, client.name)
    if previous is None or previous[0] == client.instance_id:
        return resp
    notice = (f"[Browser MCP X] This call ran in browser '{client.name}' (previous call: '{previous[1]}'). "
              f"Tab IDs and page state belong to each browser; do not reuse them across browsers.")
    resp = dict(resp)
    result = resp.get("result")
    error = resp.get("error")
    if isinstance(result, dict):
        resp["result"] = {**result, "content": [{"type": "text", "text": notice}] + list(result.get("content") or [])}
    elif isinstance(error, dict):
        resp["error"] = {**error, "message": f"{notice} {error.get('message', '')}".strip()}
    return resp


BROWSER_ARG_SCHEMA = {
    "type": "string",
    "description": "Optional. Name of the browser (Chrome profile) to run this call in, as shown by list_browsers. "
                   "Omit to use the session's selected browser.",
}

RELAY_TOOLS = [
    {
        "name": "list_browsers",
        "description": "List the browsers (Chrome profiles) connected to Browser MCP X, with the AI access the user "
                       "set for each (auto, force, block) and which one this session uses by default.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "select_browser",
        "description": "Choose the default browser (Chrome profile) for this session's later tool calls. "
                       "Any single call can still target another browser with its `browser` argument.",
        "inputSchema": {
            "type": "object",
            "properties": {"browser": {"type": "string", "description": "Browser name from list_browsers."}},
            "required": ["browser"],
        },
    },
]


def with_relay_tools(tools: list) -> list:
    out = []
    for tool in tools:
        tool = dict(tool)
        schema = dict(tool.get("inputSchema") or {"type": "object"})
        props = dict(schema.get("properties") or {})
        props.setdefault("browser", BROWSER_ARG_SCHEMA)
        schema["properties"] = props
        tool["inputSchema"] = schema
        out.append(tool)
    return out + RELAY_TOOLS


def list_browsers_text(session_id: str) -> str:
    with extension_lock:
        live = live_clients()
        if not live:
            return "No browser connected. Ask the user to open Browser MCP X and click Start."
        labels = browser_labels(live)
        selected_id = session_browser.get(session_id)
        forced = next((c for c in live if c.mode == "force"), None)
        default = None if selected_id else next((c for c in live if c.mode != "block"), None)
        lines = ["Connected browsers:"]
        for c in live:
            notes = {"auto": "auto", "force": "forced by user: every call runs here",
                     "block": "blocked by user: AI may not use it"}[c.mode]
            if c.instance_id == selected_id:
                notes += ", selected for this session"
            elif c is default and not forced:
                notes += ", default for this session"
            lines.append(f"- {labels[c.instance_id]} ({notes})")
    return "\n".join(lines)


def handle_relay_tool(name: str, args: dict, session_id: str) -> dict:
    if name == "list_browsers":
        return text_result(list_browsers_text(session_id))
    requested = str(args.get("browser") or "").strip()
    if not requested:
        return text_result("select_browser needs a `browser` name. Call list_browsers to see them.", True)
    target = resolve_browser(session_id, requested)
    session_browser[session_id] = target.instance_id
    return text_result(f"Browser '{target.name}' is now the default for this session.")


def call_extension_sync(msg: dict, timeout: float = 30.0, session_id: str = None, client=None) -> dict:
    """Forward an MCP request to the extension and wait for its JSON-RPC response.

    Each agent numbers its own requests from 1, so the client id is swapped for a
    relay-unique id on the wire and restored on the response.
    """
    client_id = msg.get("id")
    internal_id = f"bmx-{next(_internal_ids)}"
    session_id = session_id or LOCAL_SESSION_ID

    def reply(resp: dict) -> dict:
        resp = dict(resp)
        resp["id"] = client_id
        return resp

    out = dict(fix_args_mojibake(msg))
    is_tool_call = msg.get("method") == "tools/call"
    requested = None
    if is_tool_call:
        params = dict(out.get("params") or {})
        args = dict(params.get("arguments") or {})
        requested = str(args.pop("browser", "") or "").strip() or None
        params["arguments"] = args
        out["params"] = params
        if params.get("name") in ("list_browsers", "select_browser"):
            try:
                return reply({"jsonrpc": "2.0", "result": handle_relay_tool(params["name"], {**args, "browser": requested}, session_id)})
            except RoutingError as e:
                return reply({"jsonrpc": "2.0", "result": text_result(str(e), True)})

    if client is None:
        try:
            client = resolve_browser(session_id, requested)
        except RoutingError as e:
            if is_tool_call:
                return reply({"jsonrpc": "2.0", "result": text_result(f"[Browser MCP X] {e}", True)})
            return reply({"jsonrpc": "2.0", "error": {"code": -32000, "message": str(e)}})

    out["id"] = internal_id
    out["sessionId"] = session_id
    response_queue = queue.Queue(maxsize=1)
    with pending_lock:
        pending_responses[internal_id] = response_queue
    try:
        if not client.send(json.dumps(out, ensure_ascii=False)):
            return reply({
                "jsonrpc": "2.0",
                "error": {"code": -32001, "message": f"Failed to send request to browser '{client.name}'."}
            })
        try:
            resp = response_queue.get(timeout=timeout)
            if is_tool_call:
                resp = annotate_browser_switch(resp, session_id, client)
            return reply(resp)
        except queue.Empty:
            return reply({
                "jsonrpc": "2.0",
                "error": {"code": -32002, "message": f"Timeout waiting for browser '{client.name}' after {timeout}s."}
            })
    finally:
        with pending_lock:
            pending_responses.pop(internal_id, None)


TOOLS_CACHE_PATH = os.path.join(os.path.expanduser("~"), ".browser-mcp-x", "tools.json")


def load_cached_tools():
    try:
        with open(TOOLS_CACHE_PATH, encoding="utf-8") as f:
            tools = json.load(f)
        return tools if isinstance(tools, list) and tools else None
    except Exception:
        return None


def save_cached_tools(tools: list):
    try:
        os.makedirs(os.path.dirname(TOOLS_CACHE_PATH), exist_ok=True)
        with open(TOOLS_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(tools, f, ensure_ascii=False)
    except Exception as e:
        print(f"[Browser MCP X] Could not cache tool list: {e}", file=sys.stderr)


def get_tools_list() -> list:
    """Live list from the extension; else tools.json; else the last list the extension reported."""
    if is_extension_connected() or wait_for_extension(5.0):
        with extension_lock:
            live = live_clients()
        if live:
            resp = call_extension_sync({"jsonrpc": "2.0", "id": "tools-list", "method": "tools/list"},
                                       timeout=10.0, client=live[0])
            tools = resp.get("result", {}).get("tools")
            if isinstance(tools, list) and tools:
                save_cached_tools(tools)
                return with_relay_tools(tools)
    return with_relay_tools(load_tools_file() or load_cached_tools() or [])


def send_stdio(msg: dict):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_stdio_message(msg: dict):
    """Handle one MCP JSON-RPC message without requiring extension for handshake."""
    method = msg.get("method")
    msg_id = msg.get("id")

    # Notifications have no id / no response
    if method == "notifications/initialized":
        print("[Browser MCP X] Client initialized", file=sys.stderr)
        return
    if msg_id is None:
        return

    if method == "initialize":
        # Answer locally so Cursor can connect even before Chrome extension is ready
        send_stdio({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "browser-mcp-x", "version": VERSION},
            },
        })
        return

    if method == "ping":
        send_stdio({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        return

    if method == "tools/list":
        send_stdio({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": get_tools_list()}})
        return

    if method == "tools/call":
        if not is_extension_connected():
            print("[Browser MCP X] Waiting for Chrome extension...", file=sys.stderr)
            if not wait_for_extension(15.0):
                send_stdio({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32000,
                        "message": "Browser extension not connected. Install Browser MCP X, open it, and click Start.",
                    },
                })
                return
        send_stdio(call_extension_sync(msg, timeout=60.0))
        return

    # Other methods: try extension, else method-not-found
    if is_extension_connected():
        send_stdio(call_extension_sync(msg, timeout=30.0))
    else:
        send_stdio({
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })


def handle_stdio():
    """Read MCP requests from stdin; handshake locally, tool calls via extension."""
    print("[Browser MCP X] Relay ready. Connect your MCP client via stdio.", file=sys.stderr)
    print(f"[Browser MCP X] WebSocket endpoint: ws://127.0.0.1:{WS_PORT}", file=sys.stderr)
    print(f"[Browser MCP X] HTTP status endpoint: http://127.0.0.1:{MCP_PORT}", file=sys.stderr)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            handle_stdio_message(msg)
        except Exception as e:
            print(f"[Browser MCP X] Error handling message: {e}", file=sys.stderr)
            if msg.get("id") is not None:
                send_stdio({
                    "jsonrpc": "2.0",
                    "id": msg.get("id"),
                    "error": {"code": -32603, "message": str(e)},
                })


# ─── HTTP status endpoint (for health checks) ───

class StatusHandler(BaseHTTPRequestHandler):
    def _local_request_only(self) -> bool:
        """Block browsers/web pages: no Origin header, and Host must be loopback
        (defeats cross-site fetch and DNS-rebinding against the local API)."""
        if self.headers.get("Origin") is not None:
            return False
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _forbid(self):
        self.send_response(403)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"error": "Forbidden"}).encode())

    def do_GET(self):
        if not self._local_request_only():
            return self._forbid()
        with extension_lock:
            live = live_clients()
            labels = browser_labels(live)
            browsers = [{"name": labels[c.instance_id], "id": c.instance_id, "ai_access": c.mode} for c in live]

        status = {
            "name": "browser-mcp-x",
            "version": VERSION,
            "extension_connected": bool(live),
            "browsers": browsers,
            "ws_port": WS_PORT,
            "mcp_port": MCP_PORT,
            "tools": [t["name"] for t in (load_tools_file() or load_cached_tools() or [])],
        }

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(status, indent=2).encode())

    def do_POST(self):
        if not self._local_request_only():
            return self._forbid()
        if self.path == "/restart-ws":
            with extension_lock:
                connected = list(clients.values())
                clients.clear()
            for c in connected:
                c.close()
            was_connected = bool(connected)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "restarted": was_connected,
                "message": "Closed extension WebSocket connection; extension will auto-reconnect." if was_connected
                           else "No active extension connection to restart."
            }).encode())
            return

        if self.path != "/mcp":
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "Not found"}).encode())
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            msg = json.loads(body)
            msg = fix_args_mojibake(msg)
        except Exception as e:
            self.send_response(400)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Invalid JSON body: {e}"}
            }, ensure_ascii=False).encode("utf-8"))
            return

        session_id = self.headers.get(SESSION_HEADER) or "http-default"
        timeout = 55.0 if msg.get("method") == "tools/call" else 30.0
        if msg.get("method") == "tools/list":
            response = {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": get_tools_list()}}
        else:
            response = call_extension_sync(msg, timeout=timeout, session_id=session_id)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))

    def log_message(self, format, *args):
        pass  # Suppress default logging


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

def start_http_status():
    server = ThreadedHTTPServer(("127.0.0.1", MCP_PORT), StatusHandler)
    server.serve_forever()


# ─── Proxy mode: forward stdio → existing relay HTTP ───

def detect_running_relay() -> bool:
    """Return True if another relay already owns the WebSocket port."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", WS_PORT))
        probe.close()
        return False  # port free → no relay running
    except OSError:
        return True   # port taken → relay already running


def handle_stdio_proxy():
    """Proxy mode: relay.py already running — forward stdio MCP to its HTTP endpoint."""
    import urllib.request as _req
    print(f"[Browser MCP X] Relay already running. Proxy mode → http://127.0.0.1:{MCP_PORT}/mcp", file=sys.stderr)
    session_id = LOCAL_SESSION_ID

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            msg = fix_args_mojibake(msg)
        except Exception:
            continue

        method = msg.get("method")
        msg_id = msg.get("id")

        # Handle handshake locally — no round-trip needed
        if msg_id is None:
            continue
        if method == "initialize":
            send_stdio({
                "jsonrpc": "2.0", "id": msg_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "browser-mcp-x", "version": VERSION},
                },
            })
            continue
        if method == "ping":
            send_stdio({"jsonrpc": "2.0", "id": msg_id, "result": {}})
            continue

        # Forward everything else to the running relay's HTTP /mcp endpoint
        try:
            body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
            request = _req.Request(
                f"http://127.0.0.1:{MCP_PORT}/mcp",
                data=body,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    SESSION_HEADER: session_id,
                },
            )
            resp = _req.urlopen(request, timeout=65)
            send_stdio(json.loads(resp.read().decode("utf-8")))
        except Exception as e:
            if msg_id is not None:
                send_stdio({
                    "jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32603, "message": f"Proxy error: {e}"},
                })


# ─── Main ───

if __name__ == "__main__":
    # Try to exclusively claim the WebSocket port — first process wins, others proxy.
    ws_server = try_bind_ws_server()

    if ws_server is None:
        # Port already taken → another relay is the server. Run as proxy.
        try:
            handle_stdio_proxy()
        except (KeyboardInterrupt, SystemExit):
            pass
        sys.exit(0)

    print(f"""
╔══════════════════════════════════════════╗
║       Browser MCP X Relay v{VERSION}            ║
║   Zero-dependency MCP bridge for Chrome   ║
╚══════════════════════════════════════════╝

  WebSocket: ws://127.0.0.1:{WS_PORT}  (for Chrome extension)
  HTTP status: http://127.0.0.1:{MCP_PORT}  (health check)
  stdio: MCP requests from AI agent

  1. Install the Browser MCP X Chrome extension
  2. Click the extension icon → Start
  3. Configure your AI agent to use this relay

  Press Ctrl+C to stop.
""", file=sys.stderr)

    threading.Thread(target=run_ws_server, args=(ws_server,), daemon=True).start()
    threading.Thread(target=start_http_status, daemon=True).start()

    try:
        handle_stdio()
    except (KeyboardInterrupt, SystemExit):
        print("\n[Browser MCP X] Shutting down.", file=sys.stderr)
        sys.exit(0)

    # stdin EOF — keep HTTP/WebSocket servers alive
    print("[Browser MCP X] stdio ended, keeping HTTP/WebSocket server alive...", file=sys.stderr)
    import signal
    if hasattr(signal, "pause"):
        signal.pause()
    else:
        while True:
            time.sleep(3600)