"""Cross-platform zero-dependency CLI for Reflex MCP (macOS / Windows / Linux)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from reflex_mcp.ipc_watcher import collect_doctor_report
from reflex_mcp.mcp_server import send_ipc


def _parse_value(val: str) -> Any:
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if val.startswith(("{", "[")):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _parse_params(args: list[str]) -> dict[str, Any]:
    if not args:
        return {}
    if len(args) == 1 and args[0].lstrip().startswith("{"):
        return json.loads(args[0])
    out: dict[str, Any] = {}
    for item in args:
        if "=" not in item:
            raise ValueError(f"Expected JSON object or key=value, got: {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = _parse_value(v)
    return out


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print("Usage: rf (or reflex) <doctor|status|reload|bg_windows|bg_see|bg_click|bg_type|bg_plan|skill_list|skill_run|cdp_tabs|cdp_batch|bg_ocr|bg_cursor> [params]")
        return 0
    if args[0] == "doctor":
        print(json.dumps(collect_doctor_report(), ensure_ascii=False, indent=2))
        return 0
    action = "daemon_reload" if args[0] == "reload" else args[0]
    try:
        params = _parse_params(args[1:])
        timeout_s = float(params.pop("timeout_s", 25.0))
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    res = send_ipc(action, params, timeout_s=timeout_s)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    src = Path(__file__).resolve().parents[2]
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    raise SystemExit(main())
