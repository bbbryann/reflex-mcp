"""Zero-Dependency Universal MCP Server for Reflex MCP (macOS / Windows / Linux).

Architecture (SOLID / MVC / DIP):
- Model: `TOOL_DEFS` schema + `MUTATING_ACTIONS` safety classification.
- Transport (DIP): `IPCTransport` Protocol with `FileIPCTransport` (shared daemon)
  and `SmartIPCTransport` (routes to live daemon if running, otherwise runs in-process
  with zero extra background processes and ~0ms overhead).
- View / Adapter: `MCPServerView` translates MCP JSON-RPC 2.0 requests (stdio) to
  Reflex MCP actions and formats standard MCP responses with tool annotations.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

SERVER_NAME = "reflex-mcp"
SERVER_VERSION = "1.1.0"
PROTOCOL_VERSION = "2024-11-05"

MUTATING_ACTIONS = frozenset({
    "bg_click", "bg_type", "bg_menu", "bg_act", "bg_plan",
    "skill_run", "cdp_batch", "click", "type", "hotkey", "press_key",
})

READ_ONLY_ACTIONS = frozenset({
    "status", "doctor", "bg_windows", "bg_see", "skill_list", "cdp_tabs", "bg_ocr",
})

TOOL_DEFS: list[dict[str, Any]] = [
    {
        "name": "reflex_status",
        "action": "status",
        "description": "Check Reflex MCP readiness, version, mode (daemon or in-process), and Cua Driver status.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "reflex_bg_windows",
        "action": "bg_windows",
        "description": "List open desktop windows (compact: wid, pid, app, title). Optionally filter by app name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "description": "Optional app name substring filter"},
                "all": {"type": "boolean", "description": "Include hidden/untitled windows"},
            },
        },
    },
    {
        "name": "reflex_bg_see",
        "action": "bg_see",
        "description": "Inspect a window or desktop in background without stealing focus. Returns observation-bound state_id, accessibility tree, and optional screenshot path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string", "description": "Target app name (e.g. 'Finder', 'Chrome', 'Notes')"},
                "title": {"type": "string", "description": "Optional window title filter"},
                "tree": {"type": "boolean", "description": "Include accessibility tree (default true)"},
                "screenshot": {"type": "boolean", "description": "Save screenshot to ~/.reflex-mcp/outbox/latest_bg.jpg"},
            },
        },
    },
    {
        "name": "reflex_bg_click",
        "action": "bg_click",
        "description": "Background click (zero focus-steal) using state_id + (x,y) or element_token. Supports dry_run=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_id": {"type": "string", "description": "state_id returned by reflex_bg_see"},
                "app": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "element_token": {"type": "string"},
                "button": {"type": "string", "enum": ["left", "right"]},
                "clicks": {"type": "integer"},
                "strict": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reflex_bg_type",
        "action": "bg_type",
        "description": "Background text typing, single key press, or hotkey (zero focus-steal). Supports dry_run=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state_id": {"type": "string"},
                "app": {"type": "string"},
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
                "key": {"type": "string"},
                "hotkey": {"type": "string", "description": "e.g. 'Command+S' or 'Control+S'"},
                "strict": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reflex_bg_menu",
        "action": "bg_menu",
        "description": "Invoke a native app menu item in background (e.g. 'File > Save').",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "state_id": {"type": "string"},
                "app": {"type": "string"},
                "path": {"type": "string", "description": "Menu path separated by '>'"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reflex_bg_plan",
        "action": "bg_plan",
        "description": "Track 2: Execute up to 10-step branching micro-plan locally with micro-probes, human-yield watchdog, and optional save_skill compilation.",
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "state_id": {"type": "string"},
                "app": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "object"}},
                "max_steps": {"type": "integer"},
                "human_yield": {"type": "boolean"},
                "save_skill": {"type": "string", "description": "Compile successful plan into a zero-LLM Track 1 skill"},
                "description": {"type": "string"},
                "strict": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reflex_skill_save",
        "action": "skill_save",
        "description": "Track 1: Save a validated branching plan as a reusable zero-LLM local skill (~/.reflex-mcp/skills/<name>.json).",
        "inputSchema": {
            "type": "object",
            "required": ["name", "steps"],
            "properties": {
                "name": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "object"}},
                "app": {"type": "string"},
                "description": {"type": "string"},
            },
        },
    },
    {
        "name": "reflex_skill_run",
        "action": "skill_run",
        "description": "Track 1: Replay a compiled local skill at zero LLM cost with {{var}} substitution; returns fallback_to_llm=true on screen drift.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "state_id": {"type": "string"},
                "app": {"type": "string"},
                "vars": {"type": "object", "description": "Template variables for {{key}} placeholders"},
                "strict": {"type": "boolean"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reflex_skill_list",
        "action": "skill_list",
        "description": "List all compiled Track 1 local skills and their run statistics.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "reflex_skill_delete",
        "action": "skill_delete",
        "description": "Delete a compiled Track 1 local skill by name.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string"}},
        },
    },
    {
        "name": "reflex_cdp_tabs",
        "action": "cdp_tabs",
        "description": "Track 0: List open Chrome DevTools Protocol tabs on localhost (default port 9222, supports Chrome 144+ DevToolsActivePort).",
        "inputSchema": {
            "type": "object",
            "properties": {"port": {"type": "integer"}},
        },
    },
    {
        "name": "reflex_cdp_batch",
        "action": "cdp_batch",
        "description": "Track 0: Execute multiple DOM actions (click, type, press_key, eval, text, wait_selector, navigate) over a single WebSocket connection in 2-15ms/step.",
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "steps": {"type": "array", "items": {"type": "object"}},
                "url_contains": {"type": "string"},
                "title_contains": {"type": "string"},
                "port": {"type": "integer"},
                "ws_url": {"type": "string"},
            },
        },
    },
    {
        "name": "reflex_bg_ocr",
        "action": "bg_ocr",
        "description": "Native hardware-accelerated OCR (Apple Silicon ANE Vision, Windows WinRT, Linux Tesseract) with optional roi cropping. Defaults to accurate=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string"},
                "app": {"type": "string"},
                "screen_rect": {"type": "array", "items": {"type": "integer"}},
                "roi": {"type": "array", "items": {"type": "integer"}},
                "accurate": {"type": "boolean"},
            },
        },
    },
]

_TOOL_BY_NAME = {t["name"]: t for t in TOOL_DEFS}


def _tool_annotations(action: str) -> dict[str, bool]:
    is_ro = action in READ_ONLY_ACTIONS
    return {
        "readOnlyHint": is_ro,
        "destructiveHint": action == "skill_delete",
        "idempotentHint": is_ro or action in ("skill_save", "skill_delete"),
    }


def resolve_state_root() -> Path:
    for env_key in ("REFLEX_HOME", "FREEFALL_HOME"):
        env = os.environ.get(env_key, "").strip()
        if env:
            return Path(env)
    reflex_dir = Path.home() / ".reflex-mcp"
    if (reflex_dir / "turbo_status.json").exists():
        return reflex_dir
    legacy_dir = Path.home() / ".freefall"
    if (legacy_dir / "turbo_status.json").exists():
        return legacy_dir
    return reflex_dir


def is_daemon_alive(root: Path, max_age_s: float = 30.0) -> bool:
    """Return True if a healthy, recent reflex-daemon heartbeat exists at root."""
    status_file = root / "turbo_status.json"
    if not status_file.exists():
        return False
    try:
        st = json.loads(status_file.read_text(encoding="utf-8"))
        if not st.get("healthy"):
            return False
        ts = float(st.get("ts") or 0)
        if time.time() - ts > max_age_s:
            return False
        pid = int(st.get("pid") or 0)
        if pid <= 0:
            return False
        if os.name != "nt":
            try:
                os.kill(pid, 0)
            except PermissionError:
                return True
            except OSError:
                return False
        return True
    except Exception:
        return False


class IPCTransport(Protocol):
    """Dependency-Inverted transport contract for MCP -> Reflex Controller dispatch."""

    def send(self, action: str, params: dict[str, Any], timeout_s: float = 25.0) -> dict[str, Any]: ...


class FileIPCTransport:
    """Zero-network file-based atomic inbox/outbox IPC transport."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    def send(self, action: str, params: dict[str, Any], timeout_s: float = 25.0) -> dict[str, Any]:
        base = self._root or resolve_state_root()
        inbox = base / "inbox"
        outbox = base / "outbox"
        inbox.mkdir(parents=True, exist_ok=True)
        outbox.mkdir(parents=True, exist_ok=True)

        req_id = uuid.uuid4().hex[:12]
        payload = {
            "id": req_id,
            "action": action,
            "params": params,
            "created_at": time.time(),
            "timeout_s": timeout_s,
        }
        tmp = inbox / f".{req_id}.tmp"
        dest = inbox / f"{req_id}.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(dest)

        result_path = outbox / f"{req_id}.json"
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if result_path.exists():
                text = result_path.read_text(encoding="utf-8")
                result_path.unlink(missing_ok=True)
                return json.loads(text)
            time.sleep(0.01)

        dest.unlink(missing_ok=True)
        if action in MUTATING_ACTIONS and not params.get("dry_run"):
            return {
                "id": req_id,
                "ok": False,
                "tier": "reflex_mcp",
                "data": {"code": "UNCERTAIN", "reconcile": "bg_see"},
                "error": f"UNCERTAIN: timeout ({timeout_s}s) — do not blind-retry; run reflex_bg_see first",
            }
        return {
            "id": req_id,
            "ok": False,
            "tier": "reflex_mcp",
            "error": f"timeout ({timeout_s}s) — is reflex-daemon running?",
        }


class SmartIPCTransport:
    """Routes to live reflex-daemon when running; otherwise executes in-process (0 extra procs)."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._loop: asyncio.AbstractEventLoop | None = None
        self._controller: Any = None
        self._controller_root: Path | None = None

    def _ensure_inproc(self, base: Path) -> tuple[asyncio.AbstractEventLoop, Any]:
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
        if self._controller is None or self._controller_root != base:
            from .ipc_watcher import build_default_controller
            controller, _ = build_default_controller(base_dir=base)
            self._controller = controller
            self._controller_root = base
        return self._loop, self._controller

    def send(self, action: str, params: dict[str, Any], timeout_s: float = 25.0) -> dict[str, Any]:
        base = self._root or resolve_state_root()
        if is_daemon_alive(base):
            return FileIPCTransport(root=base).send(action, params, timeout_s=timeout_s)

        req_id = uuid.uuid4().hex[:12]
        if action == "status":
            from .cua import find_cua_binary
            return {
                "id": req_id,
                "ok": True,
                "tier": "inproc",
                "ms": 0,
                "data": {
                    "pid": os.getpid(),
                    "healthy": True,
                    "v": SERVER_VERSION,
                    "platform": sys.platform,
                    "mode": "in_process",
                    "daemon": False,
                    "cua": find_cua_binary() is not None,
                    "state_dir": str(base),
                    "ts": int(time.time()),
                },
            }

        if action == "doctor":
            from .ipc_watcher import collect_doctor_report
            t0 = time.monotonic()
            report = collect_doctor_report(base)
            return {
                "id": req_id,
                "ok": True,
                "tier": "inproc",
                "ms": int((time.monotonic() - t0) * 1000),
                "data": report,
            }

        from .models import CommandRequest
        loop, controller = self._ensure_inproc(base)
        req = CommandRequest(id=req_id, action=action, params=params, timeout_s=timeout_s)
        try:
            res = loop.run_until_complete(asyncio.wait_for(controller.handle(req), timeout=timeout_s))
            return res.to_dict()
        except asyncio.TimeoutError:
            if action in MUTATING_ACTIONS and not params.get("dry_run"):
                return {
                    "id": req_id,
                    "ok": False,
                    "tier": "inproc",
                    "data": {"code": "UNCERTAIN", "reconcile": "bg_see"},
                    "error": f"UNCERTAIN: timeout ({timeout_s}s) — do not blind-retry; run reflex_bg_see first",
                }
            return {
                "id": req_id,
                "ok": False,
                "tier": "inproc",
                "error": f"in-process timeout ({timeout_s}s) executing {action}",
            }

    def close(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.close()
        self._loop = None
        self._controller = None


def send_ipc(
    action: str,
    params: dict[str, Any],
    timeout_s: float = 25.0,
    root: Path | None = None,
    allow_inproc: bool = True,
) -> dict[str, Any]:
    if allow_inproc:
        tr = SmartIPCTransport(root=root)
        try:
            return tr.send(action, params, timeout_s=timeout_s)
        finally:
            tr.close()
    return FileIPCTransport(root=root).send(action, params, timeout_s=timeout_s)


def export_openai_tools() -> list[dict[str, Any]]:
    """Export OpenAI/DeepSeek-compatible function-calling `tools` schema array."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["inputSchema"],
            },
        }
        for t in TOOL_DEFS
    ]


class MCPServerView:
    """MVC View/Protocol Adapter translating MCP JSON-RPC 2.0 over stdio to IPCTransport."""

    def __init__(self, transport: IPCTransport | None = None) -> None:
        self._transport: IPCTransport = transport or SmartIPCTransport()

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

        req_id = msg.get("id")
        if msg.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "jsonrpc must be '2.0'"}}

        method = msg.get("method", "")
        params = msg.get("params") or {}

        # Notifications have no id -> no response
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "inputSchema": t["inputSchema"],
                    "annotations": _tool_annotations(t["action"]),
                }
                for t in TOOL_DEFS
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            name = str(params.get("name", ""))
            raw_args = params.get("arguments") or {}
            tdef = _TOOL_BY_NAME.get(name)
            if not tdef:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
            if not isinstance(raw_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "arguments must be an object"},
                }
            # Copy caller arguments to avoid mutating the incoming RPC message
            args = dict(raw_args)
            timeout_s = float(args.pop("timeout_s", 25.0))
            res = self._transport.send(tdef["action"], args, timeout_s=timeout_s)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                    "isError": not bool(res.get("ok")),
                },
            }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def handle_rpc_message(msg: dict[str, Any], root: Path | None = None) -> dict[str, Any] | None:
    tr = SmartIPCTransport(root=root)
    try:
        return MCPServerView(tr).handle_message(msg)
    finally:
        tr.close()


def serve_stdio(transport: IPCTransport | None = None) -> int:
    owned = transport is None
    tr: IPCTransport = transport or SmartIPCTransport()
    view = MCPServerView(transport=tr)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue
            resp = view.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        if owned and hasattr(tr, "close"):
            tr.close()  # type: ignore[attr-defined]
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--openai-tools" in args:
        print(json.dumps(export_openai_tools(), ensure_ascii=False, indent=2))
        return 0
    if "-h" in args or "--help" in args:
        print("Usage: reflex-mcp [--openai-tools]  (default: stdio MCP JSON-RPC 2.0 server)")
        return 0
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
