"""End-to-end & SOLID/DIP tests for Universal MCP Server (`ff-mcp`) & cross-platform assets."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from freefall.turbo.mcp_server import MCPServerView, TOOL_DEFS, export_openai_tools
from freefall.turbo.models import TurboEventType

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mcp_cmd() -> list[str]:
    local_bin = Path.home() / ".local" / "bin" / "ff-mcp"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    return [sys.executable, "-m", "freefall.turbo.mcp_server"]


class _MockTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], float]] = []

    def send(self, action: str, params: dict[str, Any], timeout_s: float = 25.0) -> dict[str, Any]:
        self.calls.append((action, params, timeout_s))
        return {"id": "mock1", "ok": True, "tier": "mock", "data": {"action": action, "params": params}}


def test_mcp_view_dip_annotations_and_immutability() -> None:
    transport = _MockTransport()
    view = MCPServerView(transport=transport)

    # Reject non-2.0 JSON-RPC
    bad = view.handle_message({"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert bad is not None and bad["error"]["code"] == -32600

    # Verify MCP tool annotations
    r_list = view.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r_list is not None
    by_name = {t["name"]: t for t in r_list["result"]["tools"]}
    assert by_name["ff_status"]["annotations"]["readOnlyHint"] is True
    assert by_name["ff_bg_click"]["annotations"]["readOnlyHint"] is False
    assert by_name["ff_skill_delete"]["annotations"]["destructiveHint"] is True

    # Verify caller arguments dict is NOT mutated
    caller_args = {"timeout_s": 5.0, "app": "Notes"}
    r_call = view.handle_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "ff_bg_see", "arguments": caller_args},
    })
    assert r_call is not None and r_call["result"]["isError"] is False
    assert "timeout_s" in caller_args, "caller arguments dict was mutated!"
    assert transport.calls == [("bg_see", {"app": "Notes"}, 5.0)]

    # Verify v5.0-reflex event types exist on Event-Driven model
    for ev in ("REFLEX_STEP_EXECUTED", "HUMAN_YIELD_TRIGGERED", "SKILL_REPLAYED", "SKILL_FALLBACK", "CDP_BATCH_EXECUTED"):
        assert hasattr(TurboEventType, ev)


def test_mcp_stdio_live_handshake_and_tools() -> None:
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(REPO_ROOT / "src"))
    # Ensure live daemon is reachable even inside sandboxed $HOME
    if not (Path.home() / ".freefall" / "turbo_status.json").exists():
        candidate = REPO_ROOT.parent.parent / ".freefall"
        if (candidate / "turbo_status.json").exists():
            env["FREEFALL_HOME"] = str(candidate)

    proc = subprocess.Popen(
        _mcp_cmd(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _rpc(obj: dict[str, Any], expect_reply: bool = True) -> dict[str, Any] | None:
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()
        if not expect_reply:
            return None
        line = proc.stdout.readline()
        assert line, "MCP server closed stdout unexpectedly"
        return json.loads(line)

    try:
        r_init = _rpc({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test-client", "version": "1.0"}},
        })
        assert r_init is not None and r_init["result"]["serverInfo"]["name"] == "freefall-v5-reflex"

        _rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

        r_ping = _rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        assert r_ping is not None and "result" in r_ping

        r_list = _rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert r_list is not None
        names = {t["name"] for t in r_list["result"]["tools"]}
        assert len(names) == len(TOOL_DEFS) == 14
        for expected in ("ff_status", "ff_bg_plan", "ff_skill_run", "ff_cdp_batch", "ff_bg_ocr"):
            assert expected in names

        r_status = _rpc({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "ff_status", "arguments": {}},
        })
        assert r_status is not None and r_status["result"]["isError"] is False
        payload = json.loads(r_status["result"]["content"][0]["text"])
        assert payload["ok"] is True and payload["data"]["v"] == "5.0-reflex"

        r_plan = _rpc({
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "ff_bg_plan",
                "arguments": {
                    "steps": [{"id": "s1", "op": "noop", "expect": {"kind": "always_true"}}],
                    "dry_run": True,
                },
            },
        })
        assert r_plan is not None and r_plan["result"]["isError"] is False
        plan_payload = json.loads(r_plan["result"]["content"][0]["text"])
        assert plan_payload["data"]["status"] == "DRY_RUN_OK"
    finally:
        proc.stdin.close()
        proc.wait(timeout=3)


def test_openai_deepseek_tools_export() -> None:
    tools = export_openai_tools()
    assert len(tools) == 14
    assert all(t["type"] == "function" and "parameters" in t["function"] for t in tools)
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", str(REPO_ROOT / "src"))
    out = subprocess.check_output([*_mcp_cmd(), "--openai-tools"], text=True, env=env)
    parsed = json.loads(out)
    assert len(parsed) == 14


def test_cross_platform_and_no_hardcoded_user_paths() -> None:
    assert (REPO_ROOT / "src/freefall/turbo/fast_ocr_win.ps1").exists()
    assert (REPO_ROOT / "src/freefall/turbo/ff_cli.py").exists()
    assert (REPO_ROOT / "bin/ff.cmd").exists()
    assert (REPO_ROOT / "bin/ff-mcp.cmd").exists()
    assert (REPO_ROOT / "mcp_configs/README_UNIVERSAL_AI.md").exists()
    assert (REPO_ROOT / "NOTICE.md").exists()

    # Ensure zero hardcoded personal macOS home paths in publishable source/config/test files
    import re
    pat = re.compile(r"/Users/[A-Za-z0-9._-]+/")
    leaks: list[str] = []
    for folder in ("src/freefall/turbo", "mcp_configs", "bin", "tests"):
        base = REPO_ROOT / folder
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".md", ".sh", ".cmd", ".ps1", ".swift"}:
                if pat.search(p.read_text(encoding="utf-8", errors="ignore")):
                    leaks.append(str(p.relative_to(REPO_ROOT)))
    assert not leaks, f"Hardcoded personal paths found: {leaks}"


if __name__ == "__main__":
    t0 = time.monotonic()
    test_mcp_view_dip_annotations_and_immutability()
    test_mcp_stdio_live_handshake_and_tools()
    test_openai_deepseek_tools_export()
    test_cross_platform_and_no_hardcoded_user_paths()
    print(f"ALL UNIVERSAL MCP, SOLID/DIP & ZERO-LEAK TESTS PASSED in {(time.monotonic() - t0) * 1000:.1f} ms")
