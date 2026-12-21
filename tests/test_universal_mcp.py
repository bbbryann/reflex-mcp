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

from reflex_mcp.mcp_server import MCPServerView, SmartIPCTransport, TOOL_DEFS, export_openai_tools
from reflex_mcp.models import ReflexEventType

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
        assert hasattr(ReflexEventType, ev)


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
            assert payload["ok"] is True and payload["data"]["v"] == "1.1.0"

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


def test_zero_daemon_in_process_mcp_and_installer() -> None:
    from unittest.mock import patch
    from reflex_mcp import install

    with tempfile.TemporaryDirectory(prefix="reflex_inproc_") as td:
        base = Path(td) / ".reflex-mcp"
        tr = SmartIPCTransport(root=base)
        view = MCPServerView(transport=tr)
        try:
            r_status = view.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "reflex_status", "arguments": {}}})
            assert r_status is not None and r_status["result"]["isError"] is False
            st = json.loads(r_status["result"]["content"][0]["text"])
            assert st["ok"] is True and st["tier"] == "inproc" and st["data"]["mode"] == "in_process"

            r_list = view.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "reflex_skill_list", "arguments": {}}})
            assert r_list is not None and r_list["result"]["isError"] is False

            r_plan = view.handle_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "reflex_bg_plan", "arguments": {"steps": [{"id": "s1", "op": "noop", "expect": {"kind": "always_true"}}], "dry_run": True}},
            })
            assert r_plan is not None and r_plan["result"]["isError"] is False
            assert json.loads(r_plan["result"]["content"][0]["text"])["data"]["status"] == "DRY_RUN_OK"
        finally:
            tr.close()

        # Verify installer never writes nonexistent binary path & supports .bak + idempotency
        fake_home = Path(td) / "home"
        fake_home.mkdir()
        (fake_home / ".claude.json").write_text('{"mcpServers":{"existing":{"command":"foo","args":[]}}}\n', encoding="utf-8")
        with patch("shutil.which", return_value=None), patch.object(Path, "is_file", return_value=False):
            cmd, cmd_args = install.detect_mcp_command()
            assert cmd == sys.executable and cmd_args == ["-m", "reflex_mcp.mcp_server"]

        res1 = install.install_all(fake_home, sys.executable, args=["-m", "reflex_mcp.mcp_server"], only_existing_apps=True)
        assert any(r["target"] == "Claude Code" and r["status"] == "updated" for r in res1)
        assert (fake_home / ".claude.json.bak").exists()
        saved = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
        assert "existing" in saved["mcpServers"] and "reflex-mcp" in saved["mcpServers"]

        res2 = install.install_all(fake_home, sys.executable, args=["-m", "reflex_mcp.mcp_server"], only_existing_apps=True)
        assert all(r["status"] == "unchanged" for r in res2)


def test_events_published_on_skill_and_cdp() -> None:
    import asyncio
    from unittest.mock import patch
    from reflex_mcp.cua import CuaBackgroundExecutor
    from reflex_mcp.events import AsyncEventBus
    from reflex_mcp.models import CommandRequest, ReflexEvent

    seen: list[ReflexEventType] = []

    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="reflex_ev_") as td:
            bus = AsyncEventBus()
            bus.subscribe(None, lambda ev: seen.append(ev.event_type))
            ex = CuaBackgroundExecutor(outbox_dir=Path(td) / "outbox", event_bus=bus)
            ex._skills.save_skill(
                name="ev_test",
                steps=[{"id": "s1", "op": "noop", "expect": {"kind": "always_true"}}],
            )
            r_ok = await ex.execute(CommandRequest(action="skill_run", params={"name": "ev_test", "human_yield": False}))
            assert r_ok.ok is True
            # Force fallback via missing var skill
            ex._skills.save_skill(
                name="ev_miss",
                steps=[{"id": "s1", "op": "noop", "text": "{{missing_x}}"}],
            )
            r_fb = await ex.execute(CommandRequest(action="skill_run", params={"name": "ev_miss", "human_yield": False}))
            assert r_fb.ok is True and r_fb.data.get("fallback_to_llm") is True

            with patch("reflex_mcp.cua.run_cdp_batch", return_value={"ok": True, "count": 1, "ms": 2, "via": "http"}):
                r_cdp = await ex.execute(CommandRequest(action="cdp_batch", params={"steps": [{"op": "eval", "expression": "1"}]}))
                assert r_cdp.ok is True

    asyncio.run(_run())
    assert ReflexEventType.SKILL_REPLAYED in seen
    assert ReflexEventType.SKILL_FALLBACK in seen
    assert ReflexEventType.CDP_BATCH_EXECUTED in seen


if __name__ == "__main__":
    t0 = time.monotonic()
    test_mcp_view_dip_annotations_and_immutability()
    test_mcp_stdio_live_handshake_with_headless_daemon()
    test_openai_deepseek_tools_export()
    test_zero_daemon_in_process_mcp_and_installer()
    test_events_published_on_skill_and_cdp()
    test_cross_platform_assets_and_zero_leaks()
    print(f"ALL UNIVERSAL MCP, SOLID/DIP & ZERO-LEAK TESTS PASSED in {(time.monotonic() - t0) * 1000:.1f} ms")
