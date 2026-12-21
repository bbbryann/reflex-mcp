"""Cross-platform test suite (macOS + Windows Mock/Real + Linux Real/Mock)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from reflex_mcp import ipc_watcher, reflex_engine
from reflex_mcp.mcp_server import FileIPCTransport, MCPServerView


def test_windows_dpi_aware_gdi_probe_and_winrt_ocr_mock() -> None:
    dpi_called: list[str] = []

    class _FakeShcore:
        def SetProcessDpiAwareness(self, level: int) -> int:
            dpi_called.append(f"shcore:{level}")
            return 0

    class _FakeUser32:
        def SetProcessDPIAware(self) -> int:
            dpi_called.append("user32")
            return 1

        def GetDC(self, hwnd: int) -> int:
            return 101

        def ReleaseDC(self, hwnd: int, hdc: int) -> int:
            return 1

        def GetLastInputInfo(self, ptr: object) -> int:
            return 1

    class _FakeGdi32:
        def CreateCompatibleDC(self, hdc: int) -> int:
            return 202

        def CreateCompatibleBitmap(self, hdc: int, w: int, h: int) -> int:
            return 303

        def SelectObject(self, hdc: int, obj: int) -> int:
            return 1

        def BitBlt(self, *args: object) -> int:
            return 1

        def GetDIBits(self, *args: object) -> int:
            return 1

        def DeleteObject(self, obj: int) -> int:
            return 1

        def DeleteDC(self, hdc: int) -> int:
            return 1

    class _FakeKernel32:
        def GetTickCount(self) -> int:
            return 5000

    fake_windll = SimpleNamespace(
        shcore=_FakeShcore(),
        user32=_FakeUser32(),
        gdi32=_FakeGdi32(),
        kernel32=_FakeKernel32(),
    )

    with (
        patch.object(sys, "platform", "win32"),
        patch.object(reflex_engine, "_CG", None),
        patch.object(reflex_engine, "_CF", None),
        patch.object(ctypes, "windll", fake_windll, create=True),
    ):
        digest, backend = reflex_engine.pixel_roi_hash(10, 20, 16, 16)
        assert backend == "win32_gdi"
        assert len(digest) == 16
        assert dpi_called == ["shcore:2"], f"Expected DPI awareness call, got {dpi_called}"

        idle_s = reflex_engine.HumanYieldWatchdog._windows_seconds_since_human_input()
        assert idle_s >= 0.0

        fake_proc = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "engine": "winrt_ocr", "text": "Hello Win11", "lines": ["Hello Win11"], "ms": 14}),
            stderr="",
        )
        with patch.object(subprocess, "run", return_value=fake_proc) as mock_run:
            res = reflex_engine.run_ane_ocr(image_path="C:\\tmp\\a.png", roi=(0, 0, 100, 40))
            assert res["ok"] is True and res["text"] == "Hello Win11" and res["engine"] == "winrt_ocr"
            cmd = mock_run.call_args[0][0]
            assert cmd[0] == "powershell" and "-Roi" in cmd

            # Also verify screen_rect captures BGRA -> BMP temp file cleanly on Windows
            res2 = reflex_engine.run_ane_ocr(screen_rect=(0, 0, 16, 16))
            assert res2["ok"] is True and res2["engine"] == "winrt_ocr"
            assert mock_run.call_args[0][0][-1].endswith(".bmp")


def test_linux_pixel_probe_and_tesseract_ocr_mock() -> None:
    fake_png = b"\x89PNG\r\n\x1a\nFAKE_LINUX_PIXELS"
    fake_grim = SimpleNamespace(returncode=0, stdout=fake_png, stderr=b"")
    fake_tess = SimpleNamespace(returncode=0, stdout="Hello Linux OCR\nLine 2\n", stderr="")

    with (
        patch.object(sys, "platform", "linux"),
        patch.object(reflex_engine, "_CG", None),
        patch.object(reflex_engine, "_CF", None),
        patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("grim", "tesseract") else None),
        patch.object(subprocess, "run", side_effect=[fake_grim, fake_tess]),
    ):
        digest, backend = reflex_engine.pixel_roi_hash(0, 0, 32, 32)
        assert backend == "linux_grim" and len(digest) == 16

        ocr_res = reflex_engine.run_ane_ocr(image_path="/tmp/test.png")
        assert ocr_res["ok"] is True
        assert ocr_res["engine"] == "linux_tesseract"
        assert "Hello Linux OCR" in ocr_res["text"]
        assert ocr_res["lines"] == ["Hello Linux OCR", "Line 2"]


def test_os_guarded_watcher_and_headless_ipc_roundtrip() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory(prefix="ff_xplat_") as td:
            base = Path(td)
            # Verify non-darwin platform only registers cross-platform Cua executor (no macOS AppleScript/AX)
            with patch.object(sys, "platform", "linux"):
                w_linux = ipc_watcher.build_default_watcher(base_dir=base)
                tiers = [ex.tier_name for ex in w_linux.controller._executors]
                assert tiers == ["tier2_cua"], f"Unexpected Linux executors: {tiers}"

            with patch.object(sys, "platform", "win32"):
                w_win = ipc_watcher.build_default_watcher(base_dir=base)
                tiers = [ex.tier_name for ex in w_win.controller._executors]
                assert tiers == ["tier2_cua"], f"Unexpected Windows executors: {tiers}"

            # Real headless daemon + FileIPCTransport + MCPServerView end-to-end round-trip on current OS!
            watcher = ipc_watcher.build_default_watcher(base_dir=base)
            task = asyncio.create_task(watcher.run_forever())
            try:
                await asyncio.sleep(0.05)
                view = MCPServerView(transport=FileIPCTransport(root=base))

                r_status = await asyncio.to_thread(
                    view.handle_message,
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "reflex_status", "arguments": {}},
                    },
                )
                assert r_status is not None and r_status["result"]["isError"] is False
                st_payload = json.loads(r_status["result"]["content"][0]["text"])
                assert st_payload["ok"] is True
                assert st_payload["data"]["v"] == "1.1.0"
                assert st_payload["data"]["platform"] == sys.platform
                if sys.platform == "darwin":
                    assert st_payload["data"]["wakeup"] == "kqueue"

                r_plan = await asyncio.to_thread(
                    view.handle_message,
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "reflex_bg_plan",
                            "arguments": {
                                "steps": [{"id": "s1", "op": "noop", "expect": {"kind": "always_true"}}],
                                "dry_run": True,
                            },
                        },
                    },
                )
                assert r_plan is not None and r_plan["result"]["isError"] is False
                plan_payload = json.loads(r_plan["result"]["content"][0]["text"])
                assert plan_payload["data"]["status"] == "DRY_RUN_OK"
            finally:
                watcher.request_stop()
                await task

    asyncio.run(_run())


if __name__ == "__main__":
    t0 = time.monotonic()
    test_windows_dpi_aware_gdi_probe_and_winrt_ocr_mock()
    test_linux_pixel_probe_and_tesseract_ocr_mock()
    test_os_guarded_watcher_and_headless_ipc_roundtrip()
    print(f"ALL CROSS-PLATFORM TESTS PASSED on {sys.platform} in {(time.monotonic() - t0) * 1000:.1f} ms")
