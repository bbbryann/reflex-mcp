"""Track 0: Zero-Dependency Chrome DevTools Protocol (CDP) Single-Connection Batcher.

Pure Python stdlib (socket + http.client + hashlib + struct + json) — zero external dependencies.
Supports:
- RFC6455 WebSocket handshake, masking, fragmented frame reassembly (FIN=0), Ping->Pong, and Close.
- Listing Chrome debug tabs on localhost (default port 9222).
- Single-connection `batch` execution of DOM ops (`click`, `type`, `eval`, `wait_selector`, `navigate`, `text`)
  in 2-15ms per step with zero screenshots and zero repeated WebSocket handshakes.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import time
import urllib.parse
from typing import Any

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPClientError(RuntimeError):
    """Raised on WebSocket or CDP protocol failures."""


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
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise CDPClientError("WebSocket handshake closed unexpectedly")
            buf += chunk
        header_bytes, leftover = buf.split(b"\r\n\r\n", 1)
        header_text = header_bytes.decode("latin-1")
        if "101" not in header_text.splitlines()[0]:
            sock.close()
            raise CDPClientError(f"WebSocket upgrade rejected: {header_text.splitlines()[0]}")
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
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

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
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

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


def list_cdp_tabs(port: int = 9222, timeout: float = 3.0) -> list[dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
    try:
        conn.request("GET", "/json/list")
        resp = conn.getresponse()
        raw = json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()
    tabs: list[dict[str, Any]] = []
    for item in raw:
        if item.get("type") != "page":
            continue
        tabs.append({
            "id": item.get("id", ""),
            "title": str(item.get("title", ""))[:80],
            "url": str(item.get("url", ""))[:160],
            "ws": item.get("webSocketDebuggerUrl", ""),
        })
    return tabs


def _pick_ws_url(
    ws_url: str | None = None,
    port: int = 9222,
    url_contains: str = "",
    title_contains: str = "",
) -> str:
    if ws_url:
        return ws_url
    tabs = list_cdp_tabs(port=port)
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
            return tab["ws"]
    raise CDPClientError(f"No Chrome tab matched url='{url_contains}' title='{title_contains}'")


class CDPSession:
    """Single-connection CDP command runner."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        self._ws = _MinimalWebSocket(ws_url, timeout=timeout)
        self._next_id = 1

    def __enter__(self) -> CDPSession:
        self._ws.connect()
        return self

    def __exit__(self, *_: Any) -> None:
        self._ws.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        msg = {"id": req_id, "method": method, "params": params or {}}
        self._ws.send_text(json.dumps(msg, ensure_ascii=False))
        while True:
            raw = self._ws.recv_text()
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise CDPClientError(f"CDP {method} error: {data['error']}")
                return data.get("result", {})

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


def run_cdp_batch(
    steps: list[dict[str, Any]],
    ws_url: str | None = None,
    port: int = 9222,
    url_contains: str = "",
    title_contains: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Execute a sequence of DOM operations over a single WebSocket connection."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("cdp_batch requires a non-empty 'steps' list")
    t0 = time.monotonic()
    target_ws = _pick_ws_url(ws_url=ws_url, port=port, url_contains=url_contains, title_contains=title_contains)
    results: list[dict[str, Any]] = []

    with CDPSession(target_ws, timeout=timeout) as cdp:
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
                js = (
                    f"(() => {{ const el = document.querySelector({json.dumps(sel)}); "
                    f"if (!el) return {{ok:false}}; el.focus(); "
                    f"el.value = {json.dumps(text)}; "
                    f"el.dispatchEvent(new Event('input', {{bubbles:true}})); "
                    f"el.dispatchEvent(new Event('change', {{bubbles:true}})); "
                    f"return {{ok:true}}; }})()"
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
        "count": len(results),
        "steps": results,
        "ms": int((time.monotonic() - t0) * 1000),
    }
