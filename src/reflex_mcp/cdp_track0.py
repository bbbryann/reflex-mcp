"""Track 0: Zero-Dependency Chrome DevTools Protocol (CDP) Single-Connection Batcher.

Pure Python stdlib (socket + http.client + hashlib + struct + json) — zero external dependencies.
Supports:
- Fast C-speed RFC6455 WebSocket masking, fragmented frame reassembly (FIN=0), Ping->Pong, Close.
- Classic HTTP `/json/list` discovery (with strict status checking) AND Chrome 136/144+
  `DevToolsActivePort` browser-WebSocket discovery (`Target.getTargets` + flattened `attachToTarget`).
- Single-connection `batch` execution of DOM ops (`click`, `type`, `eval`, `wait_selector`,
  `navigate`, `press_key`, `text`, `wait`, `raw`) in 2-15ms per step.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_KEY_MAP: dict[str, tuple[str, int, str]] = {
    "enter": ("Enter", 13, "\r"),
    "return": ("Enter", 13, "\r"),
    "tab": ("Tab", 9, "\t"),
    "escape": ("Escape", 27, ""),
    "esc": ("Escape", 27, ""),
    "backspace": ("Backspace", 8, ""),
    "delete": ("Delete", 46, ""),
    "space": (" ", 32, " "),
    "arrowup": ("ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", 39, ""),
    "home": ("Home", 36, ""),
    "end": ("End", 35, ""),
    "pageup": ("PageUp", 33, ""),
    "pagedown": ("PageDown", 34, ""),
}


class CDPClientError(RuntimeError):
    """Raised on WebSocket or CDP protocol failures."""


def _xor_mask(data: bytes, mask_key: bytes) -> bytes:
    """Fast stdlib C-speed WebSocket XOR masking using arbitrary-precision int."""
    n = len(data)
    if n == 0:
        return b""
    full_mask = (mask_key * ((n + 3) // 4))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(full_mask, "big")).to_bytes(n, "big")


def _devtools_active_port_candidates(explicit_path: str | None = None) -> list[Path]:
    if explicit_path:
        return [Path(explicit_path)]
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        return [
            base / "Google" / "Chrome" / "DevToolsActivePort",
            base / "Chromium" / "DevToolsActivePort",
            base / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
            base / "Microsoft Edge" / "DevToolsActivePort",
        ]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        return [
            local_app / "Google" / "Chrome" / "User Data" / "DevToolsActivePort",
            local_app / "Microsoft" / "Edge" / "User Data" / "DevToolsActivePort",
            local_app / "BraveSoftware" / "Brave-Browser" / "User Data" / "DevToolsActivePort",
            local_app / "Chromium" / "User Data" / "DevToolsActivePort",
        ]
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    return [
        cfg / "google-chrome" / "DevToolsActivePort",
        cfg / "chromium" / "DevToolsActivePort",
        cfg / "BraveSoftware" / "Brave-Browser" / "DevToolsActivePort",
        cfg / "microsoft-edge" / "DevToolsActivePort",
    ]


def find_devtools_active_port(
    port: int | None = None,
    explicit_path: str | None = None,
) -> tuple[int, str] | None:
    """Locate Chrome 136/144+ DevToolsActivePort file returning (port, ws_path)."""
    for candidate in _devtools_active_port_candidates(explicit_path):
        try:
            if not candidate.is_file():
                continue
            lines = [ln.strip() for ln in candidate.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            if len(lines) < 2:
                continue
            cand_port = int(lines[0])
            ws_path = lines[1]
            if not ws_path.startswith("/"):
                continue
            if port is not None and cand_port != int(port):
                continue
            return cand_port, ws_path
        except (OSError, ValueError):
            continue
    return None


class _MinimalWebSocket:
    """Minimal RFC6455 client supporting fragmented messages and Ping/Pong."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise CDPClientError(f"Only local ws:// Chrome CDP endpoints are supported, got: {parsed.scheme!r}")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._leftover: bytes = b""

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            sock.sendall(req.encode("ascii"))
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CDPClientError("WebSocket handshake closed unexpectedly")
                buf += chunk
        except BaseException:
            sock.close()
            raise
        header_bytes, leftover = buf.split(b"\r\n\r\n", 1)
        header_text = header_bytes.decode("latin-1")
        status_line = header_text.splitlines()[0] if header_text else ""
        if "101" not in status_line:
            sock.close()
            raise CDPClientError(f"WebSocket upgrade rejected: {status_line}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in header_text:
            sock.close()
            raise CDPClientError("Invalid Sec-WebSocket-Accept header")
        self._sock = sock
        self._leftover = leftover

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise CDPClientError("WebSocket connection closed")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        first_byte = 0x80 | (opcode & 0x0F)
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([first_byte])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        self._sock.sendall(bytes(header) + _xor_mask(payload, mask_key))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        data_opcode: int | None = None
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = _xor_mask(payload, mask_key)

            if opcode == 0x9:  # Ping -> Pong immediately
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong -> ignore
                continue
            if opcode == 0x8:  # Close
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                raise CDPClientError("WebSocket closed by remote peer")

            if opcode in (0x1, 0x2):
                data_opcode = opcode
                fragments = [payload]
            elif opcode == 0x0:
                if data_opcode is None:
                    raise CDPClientError("Unexpected continuation frame")
                fragments.append(payload)
            else:
                continue

            if fin:
                full = b"".join(fragments)
                return full.decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def __enter__(self) -> _MinimalWebSocket:
        self.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


class CDPSession:
    """Single-connection CDP command runner (supports flattened Target sessions)."""

    def __init__(self, ws_url: str, timeout: float = 10.0, session_id: str | None = None) -> None:
        self._ws = _MinimalWebSocket(ws_url, timeout=timeout)
        self._next_id = 1
        self._session_id = session_id

    def __enter__(self) -> CDPSession:
        self._ws.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self._ws.close()

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        msg: dict[str, Any] = {"id": req_id, "method": method, "params": params or {}}
        sid = session_id if session_id is not None else self._session_id
        if sid:
            msg["sessionId"] = sid
        self._ws.send_text(json.dumps(msg, ensure_ascii=False))
        while True:
            raw = self._ws.recv_text()
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise CDPClientError(f"CDP {method} error: {data['error']}")
                return data.get("result", {})

    def attach_target(self, target_id: str) -> str:
        """Attach to a page target via flattened CDP session on the same WebSocket."""
        res = self.call(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            session_id="",
        )
        sid = str(res.get("sessionId", ""))
        if not sid:
            raise CDPClientError(f"Target.attachToTarget did not return sessionId for {target_id!r}")
        self._session_id = sid
        return sid

    def eval_js(self, expression: str, await_promise: bool = True) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            raise CDPClientError(f"JS exception: {res['exceptionDetails'].get('text', res['exceptionDetails'])}")
        return res.get("result", {}).get("value")


def _list_tabs_via_http(port: int, timeout: float) -> tuple[list[dict[str, Any]] | None, int | None, str | None]:
    """Return (tabs, http_status, error_msg). tabs is None if HTTP endpoint unavailable."""
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        conn.request("GET", "/json/list")
        resp = conn.getresponse()
        body = resp.read()
        status = resp.status
    except (OSError, http.client.HTTPException) as exc:
        return None, None, str(exc)
    finally:
        conn.close()

    if status != 200:
        return None, status, f"HTTP {status} from http://127.0.0.1:{port}/json/list"
    if not body or not body.strip():
        return None, status, f"Empty response body from http://127.0.0.1:{port}/json/list"
    try:
        raw = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, status, f"Invalid JSON from /json/list: {exc}"
    if not isinstance(raw, list):
        return None, status, f"Unexpected /json/list payload type: {type(raw).__name__}"

    tabs: list[dict[str, Any]] = []
    for item in raw:
        if item.get("type") != "page":
            continue
        tabs.append({
            "id": item.get("id", ""),
            "title": str(item.get("title", ""))[:80],
            "url": str(item.get("url", ""))[:160],
            "ws": item.get("webSocketDebuggerUrl", ""),
            "target_id": item.get("id", ""),
            "via": "http",
        })
    return tabs, status, None


def _list_tabs_via_browser_ws(ws_url: str, timeout: float) -> list[dict[str, Any]]:
    with CDPSession(ws_url, timeout=timeout) as cdp:
        res = cdp.call("Target.getTargets", {})
    infos = res.get("targetInfos") or []
    tabs: list[dict[str, Any]] = []
    for item in infos:
        if item.get("type") != "page":
            continue
        tid = str(item.get("targetId", ""))
        tabs.append({
            "id": tid,
            "title": str(item.get("title", ""))[:80],
            "url": str(item.get("url", ""))[:160],
            "ws": ws_url,
            "target_id": tid,
            "via": "browser_ws",
        })
    return tabs


def _chrome_144_hint(port: int) -> str:
    return (
        "Chrome 136/144+ blocks /json/list when enabled via chrome://inspect/#remote-debugging. "
        "Click 'Allow' in Chrome's remote debugging prompt when connecting, OR launch Chrome with: "
        f"--remote-debugging-port={port} --user-data-dir=/tmp/chrome-debug"
    )


def list_cdp_tabs(
    port: int = 9222,
    timeout: float = 2.5,
    devtools_active_port: str | None = None,
) -> list[dict[str, Any]]:
    tabs, http_status, http_err = _list_tabs_via_http(port=port, timeout=timeout)
    if tabs is not None:
        return tabs

    active = find_devtools_active_port(port=port, explicit_path=devtools_active_port)
    if active is None and devtools_active_port is None:
        # Also allow any port if DevToolsActivePort exists on default Chrome profile
        active = find_devtools_active_port(port=None, explicit_path=None)

    if active is not None:
        ws_port, ws_path = active
        ws_url = f"ws://127.0.0.1:{ws_port}{ws_path}"
        try:
            return _list_tabs_via_browser_ws(ws_url, timeout=timeout)
        except (TimeoutError, socket.timeout) as exc:
            raise CDPClientError(
                f"Timed out waiting for Chrome DevToolsActivePort handshake ({ws_url}). {_chrome_144_hint(port)}"
            ) from exc
        except CDPClientError:
            raise
        except OSError as exc:
            raise CDPClientError(f"Failed connecting to DevToolsActivePort ({ws_url}): {exc}") from exc

    if http_status is not None:
        raise CDPClientError(f"{http_err}. {_chrome_144_hint(port)}")
    raise CDPClientError(
        f"No Chrome CDP endpoint on 127.0.0.1:{port} ({http_err}). "
        f"Launch Chrome with --remote-debugging-port={port} --user-data-dir=/tmp/chrome-debug"
    )


def _pick_target(
    ws_url: str | None = None,
    port: int = 9222,
    url_contains: str = "",
    title_contains: str = "",
    timeout: float = 2.5,
    devtools_active_port: str | None = None,
) -> tuple[str, str | None]:
    if ws_url:
        return ws_url, None
    tabs = list_cdp_tabs(port=port, timeout=timeout, devtools_active_port=devtools_active_port)
    if not tabs:
        raise CDPClientError(
            f"No Chrome page tabs found on port {port} (launch Chrome with --remote-debugging-port={port})"
        )
    u_filt = url_contains.strip().lower()
    t_filt = title_contains.strip().lower()
    for tab in tabs:
        if u_filt and u_filt not in tab["url"].lower():
            continue
        if t_filt and t_filt not in tab["title"].lower():
            continue
        if tab["ws"]:
            target_id = tab.get("target_id") if tab.get("via") == "browser_ws" else None
            return tab["ws"], target_id
    raise CDPClientError(f"No Chrome tab matched url='{url_contains}' title='{title_contains}'")


def _pick_ws_url(
    ws_url: str | None = None,
    port: int = 9222,
    url_contains: str = "",
    title_contains: str = "",
) -> str:
    ws, _ = _pick_target(ws_url=ws_url, port=port, url_contains=url_contains, title_contains=title_contains)
    return ws


def _dispatch_key(cdp: CDPSession, key_name: str, modifiers: int = 0) -> None:
    low = key_name.strip().lower()
    if low in _KEY_MAP:
        key, code, text = _KEY_MAP[low]
    elif len(key_name) == 1:
        key, code, text = key_name, ord(key_name.upper()), key_name
    else:
        key, code, text = key_name, 0, ""
    base_params: dict[str, Any] = {"key": key, "windowsVirtualKeyCode": code, "modifiers": modifiers}
    down_params = dict(base_params)
    down_params["type"] = "keyDown" if not text else "rawKeyDown"
    if text:
        down_params["text"] = text
    cdp.call("Input.dispatchKeyEvent", down_params)
    if text and low not in _KEY_MAP:
        cdp.call("Input.dispatchKeyEvent", {"type": "char", "text": text, "key": key, "modifiers": modifiers})
    up_params = dict(base_params)
    up_params["type"] = "keyUp"
    cdp.call("Input.dispatchKeyEvent", up_params)


def run_cdp_batch(
    steps: list[dict[str, Any]],
    ws_url: str | None = None,
    port: int = 9222,
    url_contains: str = "",
    title_contains: str = "",
    timeout: float = 10.0,
    devtools_active_port: str | None = None,
) -> dict[str, Any]:
    """Execute a sequence of DOM operations over a single WebSocket connection."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("cdp_batch requires a non-empty 'steps' list")
    t0 = time.monotonic()
    target_ws, target_id = _pick_target(
        ws_url=ws_url,
        port=port,
        url_contains=url_contains,
        title_contains=title_contains,
        timeout=min(timeout, 3.0),
        devtools_active_port=devtools_active_port,
    )
    results: list[dict[str, Any]] = []

    with CDPSession(target_ws, timeout=timeout) as cdp:
        if target_id:
            cdp.attach_target(target_id)
        for idx, step in enumerate(steps):
            op = str(step.get("op") or step.get("action") or "").strip().lower()
            s_t0 = time.monotonic()
            if op == "click":
                sel = str(step.get("selector", ""))
                if not sel:
                    raise ValueError(f"step {idx}: click requires 'selector'")
                js = (
                    f"(() => {{ const el = document.querySelector({json.dumps(sel)}); "
                    f"if (!el) return {{ok:false, err:'not_found'}}; "
                    f"el.scrollIntoView({{block:'center'}}); el.click(); return {{ok:true}}; }})()"
                )
                val = cdp.eval_js(js)
                if not isinstance(val, dict) or not val.get("ok"):
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "error": f"selector not found: {sel}",
                        "steps": results,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                results.append({"i": idx, "op": op, "ok": True, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "type":
                sel = str(step.get("selector", ""))
                text = str(step.get("text", ""))
                if not sel:
                    raise ValueError(f"step {idx}: type requires 'selector'")
                method = str(step.get("method", "auto")).lower()
                clear_first = bool(step.get("clear", True))
                focus_js = (
                    f"(() => {{ const el = document.querySelector({json.dumps(sel)}); "
                    f"if (!el) return {{ok:false}}; "
                    f"el.scrollIntoView({{block:'center'}}); el.focus(); "
                    f"const isCE = Boolean(el.isContentEditable); "
                    f"if ({json.dumps(method)} === 'cdp' || isCE) {{ "
                    f"  if ({json.dumps(clear_first)}) {{ "
                    f"    if (isCE) {{ const r = document.createRange(); r.selectNodeContents(el); const s = window.getSelection(); s.removeAllRanges(); s.addRange(r); }} "
                    f"    else if (typeof el.select === 'function') {{ el.select(); }} "
                    f"  }} "
                    f"  return {{ok:true, mode:'cdp'}}; "
                    f"}} "
                    f"const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype; "
                    f"const setter = proto && Object.getOwnPropertyDescriptor(proto, 'value')?.set; "
                    f"const nextVal = {json.dumps(text)}; "
                    f"if (setter) setter.call(el, nextVal); else el.value = nextVal; "
                    f"el.dispatchEvent(new Event('input', {{bubbles:true}})); "
                    f"el.dispatchEvent(new Event('change', {{bubbles:true}})); "
                    f"return {{ok:true, mode:'setter'}}; }})()"
                )
                val = cdp.eval_js(focus_js)
                if not isinstance(val, dict) or not val.get("ok"):
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "error": f"selector not found: {sel}",
                        "steps": results,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                if val.get("mode") == "cdp":
                    cdp.call("Input.insertText", {"text": text})
                if step.get("submit"):
                    _dispatch_key(cdp, "Enter")
                results.append({"i": idx, "op": op, "ok": True, "mode": val.get("mode"), "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "press_key":
                key_name = str(step.get("key", ""))
                if not key_name:
                    raise ValueError(f"step {idx}: press_key requires 'key'")
                _dispatch_key(cdp, key_name, int(step.get("modifiers", 0)))
                results.append({"i": idx, "op": op, "ok": True, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "eval":
                expr = str(step.get("expression") or step.get("js") or "")
                val = cdp.eval_js(expr)
                results.append({"i": idx, "op": op, "ok": True, "value": val, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "text":
                sel = str(step.get("selector", "body"))
                val = cdp.eval_js(
                    f"(() => {{ const el = document.querySelector({json.dumps(sel)}); return el ? el.innerText : null; }})()"
                )
                results.append({"i": idx, "op": op, "ok": val is not None, "text": val, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "wait_selector":
                sel = str(step.get("selector", ""))
                wait_ms = int(step.get("timeout_ms", 3000))
                deadline = time.monotonic() + wait_ms / 1000.0
                found = False
                while time.monotonic() < deadline:
                    if cdp.eval_js(f"Boolean(document.querySelector({json.dumps(sel)}))"):
                        found = True
                        break
                    time.sleep(0.03)
                if not found:
                    return {
                        "ok": False,
                        "failed_step": idx,
                        "error": f"wait_selector timeout ({wait_ms}ms): {sel}",
                        "steps": results,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                results.append({"i": idx, "op": op, "ok": True, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "navigate":
                nav_url = str(step.get("url", ""))
                cdp.call("Page.navigate", {"url": nav_url})
                if bool(step.get("wait_load", False)):
                    wait_ms = int(step.get("timeout_ms", 5000))
                    deadline = time.monotonic() + wait_ms / 1000.0
                    while time.monotonic() < deadline:
                        state = cdp.eval_js("document.readyState")
                        if state == "complete":
                            break
                        time.sleep(0.03)
                results.append({"i": idx, "op": op, "ok": True, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "wait":
                time.sleep(float(step.get("seconds", 0.1)))
                results.append({"i": idx, "op": op, "ok": True, "ms": int((time.monotonic() - s_t0) * 1000)})
            elif op == "raw":
                method = str(step.get("method", ""))
                val = cdp.call(method, step.get("params") or {})
                results.append({"i": idx, "op": op, "ok": True, "res": val, "ms": int((time.monotonic() - s_t0) * 1000)})
            else:
                raise ValueError(f"step {idx}: unsupported cdp op '{op}'")

    return {
        "ok": True,
        "ws": target_ws,
        "via": "browser_ws" if target_id else "page_ws",
        "count": len(results),
        "steps": results,
        "ms": int((time.monotonic() - t0) * 1000),
    }
