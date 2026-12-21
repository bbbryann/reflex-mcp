"""Self-contained End-to-End, SOLID/DIP & Zero-Leak tests for Reflex MCP."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from reflex_mcp.mcp_server import MCPServerView, TOOL_DEFS, export_openai_tools
from reflex_mcp.models import TurboEventType

REPO_ROOT = Path(__file__).resolve().parent.parent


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
    assert by_name["reflex_status"]["annotations"]["readOnlyHint"] is True
    assert by_name["reflex_bg_click"]["annotations"]["readOnlyHint"] is False
    assert by_name["reflex_skill_delete"]["annotations"]["destructiveHint"] is True

    # Verify caller arguments dict is NOT mutated
    caller_args = {"timeout_s": 5.0, "app": "Notes"}
    r_call = view.handle_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "reflex_bg_see", "arguments": caller_args},
    })
    assert r_call is not None and r_call["result"]["isError"] is False
    assert "timeout_s" in caller_args, "caller arguments dict was mutated!"
    assert transport.calls == [("bg_see", {"app": "Notes"}, 5.0)]

    # Verify Event-Driven model event types
    for ev in ("REFLEX_STEP_EXECUTED", "HUMAN_YIELD_TRIGGERED", "SKILL_REPLAYED", "SKILL_FALLBACK", "CDP_BATCH_EXECUTED"):
        assert hasattr(TurboEventType, ev)


def test_mcp_stdio_live_handshake_with_headless_daemon() -> None:
    with tempfile.TemporaryDirectory(prefix="reflex_mcp_e2e_") as td:
        state_dir = Path(td) / ".reflex-mcp"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["REFLEX_HOME"] = str(state_dir)

        daemon = subprocess.Popen(
            [sys.executable, "-m", "reflex_mcp"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc = None
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not (state_dir / "turbo_status.json").exists():
                time.sleep(0.03)
            assert (state_dir / "turbo_status.json").exists(), "Headless reflex-daemon failed to start"

            proc = subprocess.Popen(
                [sys.executable, "-m", "reflex_mcp.mcp_server"],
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

            r_init = _rpc({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "test-client", "version": "1.0"}},
            })
            assert r_init is not None and r_init["result"]["serverInfo"]["name"] == "reflex-mcp"

            _rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

            r_ping = _rpc({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            assert r_ping is not None and "result" in r_ping

            r_list = _rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            assert r_list is not None
            names = {t["name"] for t in r_list["result"]["tools"]}
            assert len(names) == len(TOOL_DEFS) == 14
            for expected in ("reflex_status", "reflex_bg_plan", "reflex_skill_run", "reflex_cdp_batch", "reflex_bg_ocr"):
                assert expected in names

            r_status = _rpc({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "reflex_status", "arguments": {}},
            })
            assert r_status is not None and r_status["result"]["isError"] is False
            payload = json.loads(r_status["result"]["content"][0]["text"])
            assert payload["ok"] is True and payload["data"]["v"] == "1.0.0-reflex"

            r_plan = _rpc({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "reflex_bg_plan",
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
            if proc is not None:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=3)
            daemon.terminate()
            try:
                daemon.wait(timeout=3)
            except subprocess.TimeoutExpired:
                daemon.kill()


def test_openai_deepseek_tools_export() -> None:
    tools = export_openai_tools()
    assert len(tools) == 14
    assert all(t["type"] == "function" and "parameters" in t["function"] for t in tools)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    out = subprocess.check_output([sys.executable, "-m", "reflex_mcp.mcp_server", "--openai-tools"], text=True, env=env)
    parsed = json.loads(out)
    assert len(parsed) == 14


def test_cross_platform_assets_and_zero_leaks() -> None:
    assert (REPO_ROOT / "src/reflex_mcp/fast_ocr_win.ps1").exists()
    assert (REPO_ROOT / "src/reflex_mcp/cli.py").exists()
    assert (REPO_ROOT / "bin/reflex.cmd").exists()
    assert (REPO_ROOT / "bin/reflex-mcp.cmd").exists()
    assert (REPO_ROOT / "mcp_configs/README_UNIVERSAL_AI.md").exists()
    assert (REPO_ROOT / "NOTICE.md").exists()

    pat = re.compile(r"/Users/[A-Za-z0-9._-]+/")
    leaks: list[str] = []
    stale_imports: list[str] = []
    for folder in ("src/reflex_mcp", "mcp_configs", "bin", "tests"):
        base = REPO_ROOT / folder
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".md", ".sh", ".cmd", ".ps1", ".swift"}:
                txt = p.read_text(encoding="utf-8", errors="ignore")
                if pat.search(txt):
                    leaks.append(str(p.relative_to(REPO_ROOT)))
                if p.suffix == ".py" and ("freefall" + ".turbo") in txt:
                    stale_imports.append(str(p.relative_to(REPO_ROOT)))
    assert not leaks, f"Hardcoded personal paths found: {leaks}"
    assert not stale_imports, f"Stale legacy imports found: {stale_imports}"


if __name__ == "__main__":
    t0 = time.monotonic()
    test_mcp_view_dip_annotations_and_immutability()
    test_mcp_stdio_live_handshake_with_headless_daemon()
    test_openai_deepseek_tools_export()
    test_cross_platform_assets_and_zero_leaks()
    print(f"ALL UNIVERSAL MCP, SOLID/DIP & ZERO-LEAK TESTS PASSED in {(time.monotonic() - t0) * 1000:.1f} ms")
