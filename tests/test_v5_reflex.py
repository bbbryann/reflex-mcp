"""Adversarial & integration test suite for Reflex MCP (Tracks 0, 1, 2 + Cursor)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

from reflex_mcp.build_mono_cursor import THEME_ID, build_mono_lottie, write_theme_source
from reflex_mcp.cdp_track0 import (
    CDPClientError,
    WS_GUID,
    _xor_mask,
    list_cdp_tabs,
    run_cdp_batch,
)
from reflex_mcp.reflex_engine import (
    BranchingPlanRunner,
    HumanYieldWatchdog,
    ProbeContext,
    validate_expect,
)
from reflex_mcp.skill_runner import CompiledSkillStore


def _run_mock_cdp_pair() -> tuple[socket.socket, threading.Thread, list[str]]:
    """Offline AF_UNIX socketpair RFC6455 peer testing Ping/Pong, FIN=0 fragmentation, and 3-step batch."""
    client_sock, conn = socket.socketpair()
    events: list[str] = []

    def _send_server_frame(s: socket.socket, opcode: int, payload: bytes, fin: bool = True) -> None:
        b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
        length = len(payload)
        hdr = bytes([b1, length]) if length < 126 else (bytes([b1, 126]) + struct.pack("!H", length))
        s.sendall(hdr + payload)

    def _recv_client_frame(s: socket.socket) -> tuple[int, bytes]:
        def _exact(n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                c = s.recv(n - len(buf))
                if not c:
                    raise EOFError
                buf.extend(c)
            return bytes(buf)

        b1, b2 = _exact(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _exact(8))[0]
        mask = _exact(4) if masked else b""
        payload = _exact(length)
        if masked:
            payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        return opcode, payload

    def _worker() -> None:
        try:
            while True:
                op, payload = _recv_client_frame(conn)
                if op == 0x8:
                    break
                if op == 0xA:
                    events.append("pong_received")
                    continue
                msg = json.loads(payload.decode("utf-8"))
                req_id = msg["id"]
                events.append(f"req:{req_id}")
                if req_id == 1:
                    _send_server_frame(conn, 0x9, b"hb")
                resp_obj: dict[str, Any] = {"id": req_id, "result": {"result": {"value": {"ok": True}}}}
                if req_id == 3:
                    resp_obj = {"id": req_id, "result": {"result": {"value": "hello_world"}}}
                encoded = json.dumps(resp_obj).encode("utf-8")
                if req_id == 2:
                    mid = len(encoded) // 2
                    _send_server_frame(conn, 0x1, encoded[:mid], fin=False)
                    _send_server_frame(conn, 0x0, encoded[mid:], fin=True)
                else:
                    _send_server_frame(conn, 0x1, encoded, fin=True)
        except EOFError:
            pass
        finally:
            conn.close()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return client_sock, t, events


def test_01_loop_guard_returns_max_steps_reached() -> None:
    async def _act(_s: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    runner = BranchingPlanRunner(action_runner=_act, max_steps=4)
    steps = [
        {"id": "a", "op": "noop", "on_match": "b"},
        {"id": "b", "op": "noop", "on_match": "a"},
    ]
    res = asyncio.run(runner.run(steps, human_yield=False))
    assert res["ok"] is False
    assert res["status"] == "MAX_STEPS_REACHED"
    assert res["executed"] == 4


def test_02_empty_expect_rejected_as_invalid_expect() -> None:
    for bad in (
        {"kind": "ocr_contains", "text": ""},
        {"kind": "ocr_contains", "text": "   "},
        {"kind": "pixel_hash", "x": 10, "y": 10, "hash": ""},
    ):
        try:
            validate_expect(bad)
            raise AssertionError(f"Should reject {bad}")
        except ValueError as exc:
            assert "INVALID_EXPECT" in str(exc)


def test_03_human_yield_and_foreground_self_grace() -> None:
    now = [100.0]
    idle = [0.05]  # simulates input 50ms ago
    wd = HumanYieldWatchdog(yield_window_s=0.5, grace_s=0.35, clock=lambda: now[0], idle_probe=lambda: idle[0])

    # Without foreground grace, should yield immediately
    y, _ = wd.should_yield()
    assert y is True

    # After marking own foreground action, should NOT false-trigger within 0.35s
    wd.mark_self_foreground_action()
    now[0] = 100.20
    y2, _ = wd.should_yield()
    assert y2 is False

    # After 0.35s grace expires, human movement yields again
    now[0] = 100.50
    y3, _ = wd.should_yield()
    assert y3 is True


def test_04_branching_10_step_plan_and_probes() -> None:
    calls: list[str] = []

    async def _act(s: dict[str, Any]) -> dict[str, Any]:
        calls.append(str(s.get("id")))
        return {"ok": True}

    hashes = iter(["aaaa1111", "bbbb2222"])
    probes = ProbeContext(
        pixel_hash_fn=lambda x, y, w, h: (next(hashes), "mock_cg"),
        ocr_fn=lambda **kw: {"ok": True, "ms": 12, "text": "CONTINUE"},
    )
    runner = BranchingPlanRunner(action_runner=_act, probes=probes, max_steps=10)
    steps = [
        {
            "id": "s1",
            "op": "click",
            "expect": {"kind": "pixel_changed", "x": 10, "y": 10, "timeout_ms": 50},
            "on_match": "s2",
            "on_mismatch": "stop",
        },
        {
            "id": "s2",
            "op": "click",
            "expect": {"kind": "ocr_contains", "text": "CONTINUE", "timeout_ms": 50},
            "on_match": "done",
            "on_mismatch": "stop",
        },
    ]
    res = asyncio.run(runner.run(steps, human_yield=False))
    assert res["ok"] is True
    assert res["status"] == "PLAN_COMPLETE"
    assert calls == ["s1", "s2"]


def test_05_cdp_track0_fragmented_ping_pong_batch() -> None:
    from reflex_mcp import cdp_track0

    client_sock, thread, events = _run_mock_cdp_pair()
    orig_connect = cdp_track0._MinimalWebSocket.connect

    def _fake_connect(self: Any) -> None:
        self._sock = client_sock
        self._leftover = b""

    cdp_track0._MinimalWebSocket.connect = _fake_connect  # type: ignore[method-assign]
    try:
        res = run_cdp_batch(
            steps=[
                {"op": "click", "selector": "#btn"},
                {"op": "type", "selector": "#inp", "text": "42"},
                {"op": "eval", "expression": "'hello_world'"},
            ],
            ws_url="ws://127.0.0.1:9222/devtools/page/1",
            timeout=3.0,
        )
    finally:
        cdp_track0._MinimalWebSocket.connect = orig_connect  # type: ignore[method-assign]
    thread.join(timeout=2.0)
    assert res["ok"] is True
    assert res["count"] == 3
    assert res["steps"][2]["value"] == "hello_world"
    assert "pong_received" in events


def test_06_track1_skill_runner_compile_replay_and_fallback(tmp_path: Path) -> None:
    store = CompiledSkillStore(skills_dir=tmp_path)
    steps = [
        {
            "id": "type_ans",
            "op": "type",
            "text": "{{answer}}",
            "expect": {"kind": "ocr_contains", "text": "{{expected_btn}}", "timeout_ms": 30},
            "on_match": "done",
            "on_mismatch": "stop",
        }
    ]
    saved = store.save_skill(name="duolingo_math", steps=steps, app="iPhone Mirroring", description="Answer + check")
    assert saved["saved"] == "duolingo_math"
    assert len(store.list_skills()) == 1

    captured: list[dict[str, Any]] = []

    async def _act(s: dict[str, Any]) -> dict[str, Any]:
        captured.append(s)
        return {"ok": True}

    # Replay 1: screen matches -> zero-LLM success
    ok_probes = ProbeContext(ocr_fn=lambda **kw: {"ok": True, "ms": 8, "text": "CHECK"})
    r1 = asyncio.run(
        store.run_skill(
            name="duolingo_math",
            action_runner=_act,
            variables={"answer": "42", "expected_btn": "CHECK"},
            probes=ok_probes,
            human_yield=False,
        )
    )
    assert r1["ok"] is True
    assert r1["track"] == "track1_compiled"
    assert captured[0]["text"] == "42"

    # Replay 2: screen drifted -> auto fallback_to_llm=True
    bad_probes = ProbeContext(ocr_fn=lambda **kw: {"ok": True, "ms": 8, "text": "UNEXPECTED POPUP"})
    r2 = asyncio.run(
        store.run_skill(
            name="duolingo_math",
            action_runner=_act,
            variables={"answer": "99", "expected_btn": "CHECK"},
            probes=bad_probes,
            human_yield=False,
        )
    )
    assert r2["ok"] is False
    assert r2["status"] == "EXPECT_FAILED"
    assert r2["fallback_to_llm"] is True

    # Stats updated & delete works
    meta = store.list_skills()[0]
    assert meta["runs"] == 2 and meta["successes"] == 1
    assert store.delete_skill("duolingo_math")["deleted"] is True


def test_07_mono_cursor_lottie_and_manifest(tmp_path: Path) -> None:
    lottie = build_mono_lottie()
    assert lottie["w"] == 128 and lottie["h"] == 128 and lottie["fr"] == 30 and lottie["op"] == 1
    dot_lottie = write_theme_source(tmp_path / "mono")
    assert dot_lottie.suffix == ".lottie" and dot_lottie.exists()
    theme = json.loads((dot_lottie.parent / "theme.json").read_text(encoding="utf-8"))
    assert theme["schema"] == "cua.cursor-theme/2"
    assert theme["id"] == THEME_ID
    assert len(theme["actions"]) == 12


def test_08_fast_xor_mask_correctness() -> None:
    key = b"\x37\xfa\x21\x3d"
    for size in (0, 1, 2, 3, 4, 17, 1024, 100_000):
        data = bytes((i * 13 + 7) & 0xFF for i in range(size))
        expected = bytes(b ^ key[i & 3] for i, b in enumerate(data))
        got = _xor_mask(data, key)
        assert got == expected, f"xor mismatch at size={size}"
        assert _xor_mask(got, key) == data


def test_09_cdp_chrome144_devtools_active_port_fallback_and_flattened_session(tmp_path: Path) -> None:
    from unittest.mock import patch
    from reflex_mcp import cdp_track0

    # Write fake DevToolsActivePort
    tmp_path.mkdir(parents=True, exist_ok=True)
    dap = tmp_path / "DevToolsActivePort"
    dap.write_text("9222\n/devtools/browser/test-uuid-123\n", encoding="utf-8")

    # Mock HTTP returning 404 (Chrome 144+ UI toggle)
    with patch.object(cdp_track0, "_list_tabs_via_http", return_value=(None, 404, "HTTP 404 from /json/list")):
        # Case A: no DevToolsActivePort -> clear Chrome 144+ hint error
        with patch.object(cdp_track0, "find_devtools_active_port", return_value=None):
            try:
                list_cdp_tabs(port=9222, timeout=0.5, devtools_active_port=None)
                raise AssertionError("Expected CDPClientError on HTTP 404")
            except CDPClientError as exc:
                assert "404" in str(exc) and "DevToolsActivePort" in str(exc) or "chrome://inspect" in str(exc)

        # Case B: DevToolsActivePort present -> Target.getTargets + flattened attachToTarget + Input.insertText
        client_sock, conn = socket.socketpair()
        seen_methods: list[tuple[str, str | None]] = []

        def _send_srv(s: socket.socket, payload: bytes) -> None:
            hdr = bytes([0x81, len(payload)]) if len(payload) < 126 else (bytes([0x81, 126]) + struct.pack("!H", len(payload)))
            s.sendall(hdr + payload)

        def _recv_cli(s: socket.socket) -> tuple[int, bytes]:
            def _ex(n: int) -> bytes:
                b = bytearray()
                while len(b) < n:
                    c = s.recv(n - len(b))
                    if not c:
                        raise EOFError
                    b.extend(c)
                return bytes(b)
            b1, b2 = _ex(2)
            op = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", _ex(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", _ex(8))[0]
            mk = _ex(4) if masked else b""
            pl = _ex(ln)
            return op, (_xor_mask(pl, mk) if masked else pl)

        def _srv() -> None:
            try:
                while True:
                    op, pl = _recv_cli(conn)
                    if op == 0x8:
                        break
                    msg = json.loads(pl.decode("utf-8"))
                    m = msg["method"]
                    seen_methods.append((m, msg.get("sessionId")))
                    if m == "Target.getTargets":
                        resp = {"id": msg["id"], "result": {"targetInfos": [
                            {"targetId": "T1", "type": "page", "title": "GitHub", "url": "https://github.com/bbbryann/reflex-mcp"}
                        ]}}
                    elif m == "Target.attachToTarget":
                        assert msg["params"]["flatten"] is True
                        resp = {"id": msg["id"], "result": {"sessionId": "S1"}}
                    elif m == "Runtime.evaluate":
                        resp = {"id": msg["id"], "result": {"result": {"value": {"ok": True, "mode": "cdp"}}}}
                    else:
                        resp = {"id": msg["id"], "result": {}}
                    _send_srv(conn, json.dumps(resp).encode("utf-8"))
            except EOFError:
                pass
            finally:
                conn.close()

        # First test tab discovery via DevToolsActivePort
        t1 = threading.Thread(target=_srv, daemon=True)
        t1.start()
        orig_connect = cdp_track0._MinimalWebSocket.connect
        try:
            def _fake_connect(self: Any) -> None:
                self._sock = client_sock
                self._leftover = b""
            cdp_track0._MinimalWebSocket.connect = _fake_connect  # type: ignore[method-assign]
            tabs = list_cdp_tabs(port=9222, timeout=1.0, devtools_active_port=str(dap))
            assert len(tabs) == 1 and tabs[0]["via"] == "browser_ws" and tabs[0]["target_id"] == "T1"
        finally:
            cdp_track0._MinimalWebSocket.connect = orig_connect  # type: ignore[method-assign]
        t1.join(timeout=2.0)

        # Now test flattened batch execution over a fresh socketpair
        client_sock2, conn2 = socket.socketpair()
        conn = conn2  # reuse handler closure variable
        t2 = threading.Thread(target=_srv, daemon=True)
        t2.start()
        try:
            def _fake_connect2(self: Any) -> None:
                self._sock = client_sock2
                self._leftover = b""
            cdp_track0._MinimalWebSocket.connect = _fake_connect2  # type: ignore[method-assign]
            with patch.object(cdp_track0, "list_cdp_tabs", return_value=tabs):
                res = run_cdp_batch(
                    steps=[
                        {"op": "type", "selector": "#q", "text": "reflex-mcp", "method": "cdp", "submit": True},
                        {"op": "press_key", "key": "Escape"},
                    ],
                    devtools_active_port=str(dap),
                    timeout=2.0,
                )
            assert res["ok"] is True and res["via"] == "browser_ws"
            assert ("Target.attachToTarget", None) in seen_methods
            assert ("Input.insertText", "S1") in seen_methods
            assert ("Input.dispatchKeyEvent", "S1") in seen_methods
        finally:
            cdp_track0._MinimalWebSocket.connect = orig_connect  # type: ignore[method-assign]
        t2.join(timeout=2.0)


def test_10_track1_missing_vars_and_async_ocr_probe(tmp_path: Path) -> None:
    store = CompiledSkillStore(skills_dir=tmp_path)
    store.save_skill(
        name="search_repo",
        steps=[{"id": "t", "op": "type", "text": "{{repo}}", "expect": {"kind": "ocr_contains", "text": "{{expected}}"}}],
    )

    async def _act(_s: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    miss = asyncio.run(store.run_skill("search_repo", action_runner=_act, variables={"repo": "reflex-mcp"}, human_yield=False))
    assert miss["ok"] is False
    assert miss["status"] == "MISSING_VARS"
    assert miss["missing_vars"] == ["expected"]
    assert miss["fallback_to_llm"] is True

    # Verify BranchingPlanRunner awaits async ocr_fn cleanly
    async def _async_ocr(**_kw: Any) -> dict[str, Any]:
        await asyncio.sleep(0.005)
        return {"ok": True, "ms": 5, "text": "READY_ASYNC"}

    runner = BranchingPlanRunner(action_runner=_act, probes=ProbeContext(ocr_fn=_async_ocr))
    r = asyncio.run(runner.run([{"id": "s1", "op": "noop", "expect": {"kind": "ocr_contains", "text": "READY_ASYNC", "timeout_ms": 50}}], human_yield=False))
    assert r["ok"] is True and r["status"] == "PLAN_COMPLETE"


if __name__ == "__main__":
    import tempfile

    t0 = time.monotonic()
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        test_01_loop_guard_returns_max_steps_reached()
        test_02_empty_expect_rejected_as_invalid_expect()
        test_03_human_yield_and_foreground_self_grace()
        test_04_branching_10_step_plan_and_probes()
        test_05_cdp_track0_fragmented_ping_pong_batch()
        test_06_track1_skill_runner_compile_replay_and_fallback(p / "skills")
        test_07_mono_cursor_lottie_and_manifest(p / "cursor")
        test_08_fast_xor_mask_correctness()
        test_09_cdp_chrome144_devtools_active_port_fallback_and_flattened_session(p / "dap")
        test_10_track1_missing_vars_and_async_ocr_probe(p / "skills_miss")
    print(f"ALL 10 v1.1.0-reflex TESTS PASSED in {(time.monotonic() - t0) * 1000:.1f} ms")
