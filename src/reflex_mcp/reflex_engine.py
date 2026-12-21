"""Track 2: Reflex MCP Engine — 10-Step Branching Micro-Plan + Local Micro-Probes.

Zero-dependency core designed for M1 8GB:
- `BranchingPlanRunner`: executes up to N steps (default 10) with conditional branching
  (`on_match`, `on_mismatch`), hard loop protection (`MAX_STEPS_REACHED`), and strict
  `expect` validation (rejecting empty text/hash traps with `INVALID_EXPECT`).
- `HumanYieldWatchdog`: macOS `CGEventSourceSecondsSinceLastEventType` check with a
  0.35s foreground self-action grace window so foreground steps never self-trigger yields.
- `MicroPixelProbe`: zero-subprocess CoreGraphics `CGWindowListCreateImage` 32x32 px
  ROI `blake2b` hash in RAM, with automatic fallback to `screencapture -x -R`.
- `ANEOcrProbe`: invokes natively compiled Apple Silicon ANE `fast_ocr` binary with `--roi`.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import inspect
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

DEFAULT_MAX_STEPS = 10
HARD_MAX_STEPS = 25
DEFAULT_YIELD_WINDOW_S = 0.50
SELF_FOREGROUND_GRACE_S = 0.35

# macOS Quartz CGEventType constants
_K_CG_EVENT_SOURCE_HID = 1
_K_CG_EVENT_LEFT_MOUSE_DOWN = 1
_K_CG_EVENT_RIGHT_MOUSE_DOWN = 3
_K_CG_EVENT_MOUSE_MOVED = 5
_K_CG_EVENT_KEY_DOWN = 10


class _CGRect(ctypes.Structure):
    class _CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    class _CGSize(ctypes.Structure):
        _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

    _fields_ = [("origin", _CGPoint), ("size", _CGSize)]


def _load_coregraphics() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        return cg
    except OSError:
        return None


_CG = _load_coregraphics()
if _CG is not None:
    try:
        _CG.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        _CG.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        _CG.CGWindowListCreateImage.argtypes = [_CGRect, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
        _CG.CGWindowListCreateImage.restype = ctypes.c_void_p
        _CG.CGImageGetDataProvider.argtypes = [ctypes.c_void_p]
        _CG.CGImageGetDataProvider.restype = ctypes.c_void_p
        _CG.CGDataProviderCopyData.argtypes = [ctypes.c_void_p]
        _CG.CGDataProviderCopyData.restype = ctypes.c_void_p
        _CG.CGImageRelease.argtypes = [ctypes.c_void_p]
        _CG.CGImageRelease.restype = None
    except AttributeError:
        _CG = None

_CF: ctypes.CDLL | None = None
if sys.platform == "darwin":
    try:
        _CF = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        _CF.CFDataGetLength.argtypes = [ctypes.c_void_p]
        _CF.CFDataGetLength.restype = ctypes.c_long
        _CF.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
        _CF.CFDataGetBytePtr.restype = ctypes.POINTER(ctypes.c_uint8)
        _CF.CFRelease.argtypes = [ctypes.c_void_p]
        _CF.CFRelease.restype = None
    except (OSError, AttributeError):
        _CF = None


def find_fast_ocr_binary(auto_compile: bool = True) -> str | None:
    candidates = [
        str(Path.home() / ".reflex-mcp" / "bin" / "fast_ocr"),
        str(Path.home() / ".local" / "bin" / "fast_ocr"),
    ]
    for p in candidates:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    found = shutil.which("fast_ocr")
    if found:
        return found
    if auto_compile and sys.platform == "darwin":
        src = Path(__file__).resolve().parent / "fast_ocr.swift"
        swiftc = shutil.which("swiftc")
        if src.is_file() and swiftc:
            out_dir = Path.home() / ".reflex-mcp" / "bin"
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / "fast_ocr"
            tmp = out_dir / f".fast_ocr.{os.getpid()}.tmp"
            try:
                proc = subprocess.run(
                    [swiftc, "-O", str(src), "-o", str(tmp)],
                    capture_output=True,
                    text=True,
                    timeout=60.0,
                    check=False,
                )
                if proc.returncode == 0 and tmp.is_file():
                    os.replace(tmp, target)
                    os.chmod(target, 0o755)
                    return str(target)
            except Exception:
                pass
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
    return None


def _win32_capture_bgra(x: int, y: int, w: int, h: int) -> bytes:
    """Capture a screen rectangle on Windows as top-down 32-bit BGRA bytes (DPI-aware)."""
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
    try:
        shcore = getattr(ctypes.windll, "shcore", None)  # type: ignore[attr-defined]
        if shcore is not None:
            shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        else:
            user32.SetProcessDPIAware()
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass
    hdc_screen = user32.GetDC(0)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    gdi32.SelectObject(hdc_mem, hbmp)
    gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, 0x00CC0020)

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32), ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16), ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32), ("biClrImportant", ctypes.c_uint32),
        ]

    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    buf = (ctypes.c_ubyte * (w * h * 4))()
    gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_mem)
    user32.ReleaseDC(0, hdc_screen)
    return bytes(buf)


def _encode_bmp_bgra32(bgra: bytes, w: int, h: int) -> bytes:
    """Encode top-down 32-bit BGRA pixels into a valid uncompressed BMP (zero deps)."""
    file_size = 54 + len(bgra)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(bgra), 2835, 2835, 0, 0)
    return file_header + dib_header + bgra


def _linux_capture_png(x: int, y: int, w: int, h: int) -> tuple[bytes, str] | None:
    """Capture a screen rectangle on Linux via grim, ImageMagick import, maim, or scrot."""
    linux_cmds: list[tuple[str, list[str]]] = []
    if shutil.which("grim"):
        linux_cmds.append(("linux_grim", ["grim", "-g", f"{x},{y} {w}x{h}", "-"]))
    if shutil.which("import"):
        linux_cmds.append(("linux_import", ["import", "-window", "root", "-crop", f"{w}x{h}+{x}+{y}", "png:-"]))
    if shutil.which("maim"):
        linux_cmds.append(("linux_maim", ["maim", "-g", f"{w}x{h}+{x}+{y}", "-f", "png"]))
    for backend, cmd in linux_cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=3.0, check=False)
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout, backend
        except Exception:
            continue
    if shutil.which("scrot"):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_path = tf.name
        try:
            proc = subprocess.run(
                ["scrot", "-o", "-a", f"{x},{y},{w},{h}", tmp_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3.0, check=False,
            )
            if proc.returncode == 0 and os.path.exists(tmp_path):
                data = Path(tmp_path).read_bytes()
                if data:
                    return data, "linux_scrot"
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def pixel_roi_hash(x: int, y: int, w: int = 32, h: int = 32) -> tuple[str, str]:
    """Return (blake2b_16hex, backend) for a small screen ROI with zero-subprocess CG fast path."""
    w = max(1, min(int(w), 512))
    h = max(1, min(int(h), 512))
    x = int(x)
    y = int(y)

    if _CG is not None and _CF is not None:
        rect = _CGRect(_CGRect._CGPoint(float(x), float(y)), _CGRect._CGSize(float(w), float(h)))
        # kCGWindowListOptionOnScreenOnly = 1, kCGNullWindowID = 0, kCGWindowImageNominalResolution = 16
        img = _CG.CGWindowListCreateImage(rect, 1, 0, 16)
        if img:
            try:
                provider = _CG.CGImageGetDataProvider(img)
                if provider:
                    cf_data = _CG.CGDataProviderCopyData(provider)
                    if cf_data:
                        try:
                            length = _CF.CFDataGetLength(cf_data)
                            if length > 0:
                                ptr = _CF.CFDataGetBytePtr(cf_data)
                                raw = ctypes.string_at(ptr, length)
                                return hashlib.blake2b(raw, digest_size=8).hexdigest(), "coregraphics"
                        finally:
                            _CF.CFRelease(cf_data)
            finally:
                _CG.CGImageRelease(img)

    # Fallback: screencapture -x -R x,y,w,h (macOS)
    if sys.platform == "darwin" and shutil.which("screencapture"):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_path = tf.name
        try:
            proc = subprocess.run(
                ["screencapture", "-x", "-R", f"{x},{y},{w},{h}", tmp_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0 and os.path.exists(tmp_path):
                data = Path(tmp_path).read_bytes()
                if data:
                    return hashlib.blake2b(data, digest_size=8).hexdigest(), "screencapture"
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # Windows zero-dependency GDI32 BitBlt 32x32 RAM probe (with High-DPI awareness)
    if sys.platform == "win32":
        try:
            raw = _win32_capture_bgra(x, y, w, h)
            return hashlib.blake2b(raw, digest_size=8).hexdigest(), "win32_gdi"
        except Exception:
            pass

    # Linux Wayland/X11 micro-pixel probe (grim -> ImageMagick import -> maim -> scrot)
    if sys.platform.startswith("linux"):
        captured = _linux_capture_png(x, y, w, h)
        if captured is not None:
            data, backend = captured
            return hashlib.blake2b(data, digest_size=8).hexdigest(), backend

    raise RuntimeError("MicroPixelProbe failed: no platform pixel probe returned pixels")


def run_ane_ocr(
    image_path: str | None = None,
    screen_rect: tuple[int, int, int, int] | None = None,
    roi: tuple[int, int, int, int] | None = None,
    accurate: bool = True,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Run native OS OCR (macOS ANE Vision, Windows WinRT OCR, or Linux Tesseract)."""
    if sys.platform == "win32":
        ps1 = Path(__file__).resolve().parent / "fast_ocr_win.ps1"
        if not ps1.exists():
            raise RuntimeError(f"Windows OCR helper missing: {ps1}")
        tmp_bmp: str | None = None
        target_img = image_path
        if not target_img and screen_rect is not None:
            sx, sy, sw, sh = (int(v) for v in screen_rect)
            bgra = _win32_capture_bgra(sx, sy, max(1, sw), max(1, sh))
            with tempfile.NamedTemporaryFile(suffix=".bmp", delete=False) as tf:
                tmp_bmp = tf.name
                tf.write(_encode_bmp_bgra32(bgra, max(1, sw), max(1, sh)))
            target_img = tmp_bmp
        if not target_img:
            raise ValueError("Windows OCR requires image_path or screen_rect")
        try:
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), str(target_img)]
            if roi is not None:
                cmd.extend(["-Roi", ",".join(str(int(v)) for v in roi)])
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            out = proc.stdout.strip()
            if not out:
                raise RuntimeError(proc.stderr.strip() or f"fast_ocr_win.ps1 exited with {proc.returncode}")
            data = json.loads(out)
            data.setdefault("engine", "winrt_ocr")
            return data
        finally:
            if tmp_bmp:
                try:
                    os.unlink(tmp_bmp)
                except OSError:
                    pass

    if sys.platform.startswith("linux"):
        tess = shutil.which("tesseract")
        if not tess:
            raise RuntimeError("Linux OCR requires tesseract (install: sudo apt install tesseract-ocr)")
        tmp_cap: str | None = None
        target_img = str(image_path) if image_path else ""
        if not target_img and screen_rect is not None:
            sx, sy, sw, sh = (int(v) for v in screen_rect)
            captured = _linux_capture_png(sx, sy, max(1, sw), max(1, sh))
            if captured is None:
                raise RuntimeError("Linux screen_rect capture failed (install grim, imagemagick, maim, or scrot)")
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp_cap = tf.name
                tf.write(captured[0])
            target_img = tmp_cap
        if not target_img:
            raise ValueError("Linux OCR requires image_path or screen_rect")
        t0 = time.monotonic()
        cropped_tmp: str | None = None
        if roi is not None:
            try:
                from PIL import Image  # optional
                rx, ry, rw, rh = (int(v) for v in roi)
                with Image.open(target_img) as im:
                    crop = im.crop((rx, ry, rx + rw, ry + rh))
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                        cropped_tmp = tf.name
                    crop.save(cropped_tmp)
                    target_img = cropped_tmp
            except Exception:
                pass
        try:
            proc = subprocess.run(
                [tess, target_img, "stdout", "--psm", "6"],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"tesseract exited with {proc.returncode}")
            text = proc.stdout.strip()
            lines = [ln for ln in text.splitlines() if ln.strip()]
            return {
                "ok": True,
                "engine": "linux_tesseract",
                "text": text,
                "lines": lines,
                "ms": int((time.monotonic() - t0) * 1000),
            }
        finally:
            for p in (cropped_tmp, tmp_cap):
                if p:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

    binary = find_fast_ocr_binary(auto_compile=True)
    if not binary:
        raise RuntimeError("fast_ocr binary not found (and swiftc unavailable to auto-compile fast_ocr.swift)")
    cmd = [binary]
    if screen_rect is not None:
        cmd.extend(["--screen-rect", ",".join(str(int(v)) for v in screen_rect)])
    elif image_path:
        cmd.append(str(image_path))
    else:
        raise ValueError("run_ane_ocr requires image_path or screen_rect")
    if roi is not None:
        cmd.extend(["--roi", ",".join(str(int(v)) for v in roi)])
    if accurate:
        cmd.append("--accurate")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    out = proc.stdout.strip()
    if not out:
        raise RuntimeError(proc.stderr.strip() or f"fast_ocr exited with {proc.returncode}")
    data = json.loads(out)
    data.setdefault("engine", "macos_ane_vision")
    return data


class HumanYieldWatchdog:
    """Detects recent human mouse/keyboard input and yields immediately."""

    def __init__(
        self,
        yield_window_s: float = DEFAULT_YIELD_WINDOW_S,
        grace_s: float = SELF_FOREGROUND_GRACE_S,
        clock: Callable[[], float] | None = None,
        idle_probe: Callable[[], float] | None = None,
    ) -> None:
        self.yield_window_s = max(0.05, float(yield_window_s))
        self.grace_s = max(0.0, float(grace_s))
        self._clock = clock or time.monotonic
        self._idle_probe = idle_probe or self._macos_seconds_since_human_input
        self._last_self_fg_at: float = -1e9

    def mark_self_foreground_action(self) -> None:
        self._last_self_fg_at = self._clock()

    @staticmethod
    def _windows_seconds_since_human_input() -> float:
        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return 9999.0
        tick = kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0

    @staticmethod
    def _macos_seconds_since_human_input() -> float:
        if sys.platform == "win32":
            try:
                return HumanYieldWatchdog._windows_seconds_since_human_input()
            except Exception:
                return 9999.0
        if _CG is None:
            if shutil.which("xprintidle"):
                try:
                    out = subprocess.check_output(["xprintidle"], text=True, timeout=0.5).strip()
                    return int(out) / 1000.0
                except Exception:
                    pass
            return 9999.0
        vals = [
            _CG.CGEventSourceSecondsSinceLastEventType(_K_CG_EVENT_SOURCE_HID, ev)
            for ev in (
                _K_CG_EVENT_LEFT_MOUSE_DOWN,
                _K_CG_EVENT_RIGHT_MOUSE_DOWN,
                _K_CG_EVENT_MOUSE_MOVED,
                _K_CG_EVENT_KEY_DOWN,
            )
        ]
        return min(vals) if vals else 9999.0

    def should_yield(self) -> tuple[bool, float]:
        now = self._clock()
        if (now - self._last_self_fg_at) <= self.grace_s:
            return False, 9999.0
        idle_s = float(self._idle_probe())
        return idle_s < self.yield_window_s, idle_s


def validate_expect(expect: dict[str, Any]) -> None:
    """Strictly validate an `expect` block — blocks empty-string/hash traps."""
    if not isinstance(expect, dict):
        raise ValueError("INVALID_EXPECT: expect must be an object")
    kind = str(expect.get("kind", "")).strip().lower()
    if kind in ("ocr_contains", "ocr_not_contains", "title_contains"):
        txt = expect.get("text")
        if not isinstance(txt, str) or not txt.strip():
            raise ValueError(f"INVALID_EXPECT: '{kind}' requires non-empty 'text'")
    elif kind == "pixel_hash":
        h = expect.get("hash")
        if not isinstance(h, str) or not h.strip():
            raise ValueError("INVALID_EXPECT: 'pixel_hash' requires non-empty 'hash'")
        if "x" not in expect or "y" not in expect:
            raise ValueError("INVALID_EXPECT: 'pixel_hash' requires 'x' and 'y'")
    elif kind == "pixel_changed":
        if "x" not in expect or "y" not in expect:
            raise ValueError("INVALID_EXPECT: 'pixel_changed' requires 'x' and 'y'")
    elif kind in ("always_true", "always_false"):
        pass
    else:
        raise ValueError(f"INVALID_EXPECT: unsupported expect kind '{kind}'")


def validate_plan(steps: list[dict[str, Any]]) -> None:
    if not isinstance(steps, list) or not steps:
        raise ValueError("Plan requires a non-empty 'steps' list")
    id_set = {str(s["id"]) for s in steps if isinstance(s, dict) and s.get("id") is not None}
    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            raise ValueError(f"Step {idx} must be a JSON object")
        op = str(step.get("op") or step.get("action") or "").strip().lower()
        if not op:
            raise ValueError(f"Step {idx} missing 'op'")
        if "expect" in step and step["expect"] is not None:
            validate_expect(step["expect"])
        for branch_key in ("on_match", "on_mismatch"):
            target = step.get(branch_key)
            if target is None or target in ("next", "done", "stop"):
                continue
            if isinstance(target, int):
                if not (0 <= target < len(steps)):
                    raise ValueError(f"Step {idx} {branch_key} index {target} out of range")
            elif isinstance(target, str):
                if target not in id_set:
                    raise ValueError(f"Step {idx} {branch_key} target '{target}' not found in step ids")
            else:
                raise ValueError(f"Step {idx} invalid {branch_key}: {target!r}")


@dataclass
class ProbeContext:
    pixel_hash_fn: Callable[[int, int, int, int], tuple[str, str]] = pixel_roi_hash
    ocr_fn: Callable[..., dict[str, Any]] = run_ane_ocr
    title_fn: Callable[[], Awaitable[str]] | None = None


class BranchingPlanRunner:
    """Executes up to `max_steps` branching steps with local micro-probes & human-yield guard."""

    def __init__(
        self,
        action_runner: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        watchdog: HumanYieldWatchdog | None = None,
        probes: ProbeContext | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
    ) -> None:
        self._action_runner = action_runner
        self._watchdog = watchdog or HumanYieldWatchdog()
        self._probes = probes or ProbeContext()
        self.max_steps = max(1, min(int(max_steps), HARD_MAX_STEPS))

    async def _eval_expect(self, expect: dict[str, Any], before_hash: str | None) -> tuple[bool, dict[str, Any]]:
        kind = str(expect.get("kind", "")).strip().lower()
        timeout_ms = int(expect.get("timeout_ms", 600))
        poll_ms = max(15, int(expect.get("poll_ms", 40)))
        deadline = time.monotonic() + timeout_ms / 1000.0

        while True:
            detail: dict[str, Any] = {"kind": kind}
            matched = False
            if kind == "always_true":
                matched = True
            elif kind == "always_false":
                matched = False
            elif kind == "pixel_hash":
                h, backend = self._probes.pixel_hash_fn(
                    int(expect["x"]), int(expect["y"]), int(expect.get("w", 32)), int(expect.get("h", 32))
                )
                detail["hash"] = h
                detail["backend"] = backend
                matched = h == str(expect["hash"]).strip()
            elif kind == "pixel_changed":
                h, backend = self._probes.pixel_hash_fn(
                    int(expect["x"]), int(expect["y"]), int(expect.get("w", 32)), int(expect.get("h", 32))
                )
                detail["hash"] = h
                detail["before"] = before_hash
                detail["backend"] = backend
                matched = before_hash is not None and h != before_hash
            elif kind in ("ocr_contains", "ocr_not_contains"):
                needle = str(expect["text"]).strip()
                case_sensitive = bool(expect.get("case_sensitive", False))
                srect = expect.get("screen_rect")
                roi = expect.get("roi")
                res = self._probes.ocr_fn(
                    image_path=expect.get("image_path"),
                    screen_rect=tuple(srect) if srect else None,
                    roi=tuple(roi) if roi else None,
                    accurate=bool(expect.get("accurate", True)),
                )
                if inspect.isawaitable(res):
                    res = await res
                hay = str(res.get("text", ""))
                found = (needle in hay) if case_sensitive else (needle.lower() in hay.lower())
                matched = found if kind == "ocr_contains" else (not found)
                detail["ocr_ms"] = res.get("ms", 0)
                detail["matched_text"] = found
            elif kind == "title_contains":
                needle = str(expect["text"]).strip().lower()
                title = await self._probes.title_fn() if self._probes.title_fn else ""
                matched = needle in title.lower()
                detail["title"] = title[:60]

            if matched or time.monotonic() >= deadline:
                return matched, detail
            await asyncio.sleep(poll_ms / 1000.0)

    def _resolve_next(self, directive: Any, current_idx: int, id_to_idx: dict[str, int], total: int) -> int | str:
        if directive is None or directive == "next":
            nxt = current_idx + 1
            return nxt if nxt < total else "done"
        if directive in ("done", "stop"):
            return directive
        if isinstance(directive, int):
            return directive
        return id_to_idx[str(directive)]

    async def run(
        self,
        steps: list[dict[str, Any]],
        human_yield: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            validate_plan(steps)
        except ValueError as exc:
            code = "INVALID_EXPECT" if "INVALID_EXPECT" in str(exc) else "INVALID_PLAN"
            return {
                "ok": False,
                "status": code,
                "error": str(exc),
                "executed": 0,
                "trace": [],
                "ms": int((time.monotonic() - t0) * 1000),
            }

        if dry_run:
            return {
                "ok": True,
                "status": "DRY_RUN_OK",
                "step_count": len(steps),
                "max_steps": self.max_steps,
                "ms": int((time.monotonic() - t0) * 1000),
            }

        id_to_idx = {str(s["id"]): i for i, s in enumerate(steps) if s.get("id") is not None}
        trace: list[dict[str, Any]] = []
        idx = 0
        executed = 0

        while True:
            if executed >= self.max_steps:
                return {
                    "ok": False,
                    "status": "MAX_STEPS_REACHED",
                    "error": f"Plan hit max_steps={self.max_steps} guard (possible loop)",
                    "executed": executed,
                    "trace": trace,
                    "ms": int((time.monotonic() - t0) * 1000),
                }

            if human_yield:
                should_y, idle_s = self._watchdog.should_yield()
                if should_y:
                    return {
                        "ok": False,
                        "status": "HUMAN_YIELD",
                        "error": f"Human input detected {idle_s:.2f}s ago — yielded cleanly",
                        "paused_at": idx,
                        "executed": executed,
                        "trace": trace,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }

            step = steps[idx]
            expect = step.get("expect")
            before_hash: str | None = None
            if isinstance(expect, dict) and str(expect.get("kind", "")).lower() == "pixel_changed":
                before_hash, _ = self._probes.pixel_hash_fn(
                    int(expect["x"]), int(expect["y"]), int(expect.get("w", 32)), int(expect.get("h", 32))
                )

            if str(step.get("delivery_mode", "background")).lower() == "foreground":
                self._watchdog.mark_self_foreground_action()

            step_t0 = time.monotonic()
            op = str(step.get("op") or step.get("action") or "").strip().lower()
            if op == "wait":
                await asyncio.sleep(float(step.get("seconds", 0.1)))
                act_res: dict[str, Any] = {"ok": True}
            elif op == "noop":
                act_res = {"ok": True}
            else:
                act_res = await self._action_runner(step)
            executed += 1

            entry: dict[str, Any] = {
                "i": idx,
                "id": step.get("id"),
                "op": op,
                "ms": int((time.monotonic() - step_t0) * 1000),
            }
            if isinstance(act_res, dict) and "ok" in act_res:
                entry["act_ok"] = act_res["ok"]

            if expect is not None:
                matched, probe_detail = await self._eval_expect(expect, before_hash)
                entry["expect_ok"] = matched
                entry["probe"] = probe_detail
                trace.append(entry)
                directive = step.get("on_match", "next") if matched else step.get("on_mismatch", "stop")
                nxt = self._resolve_next(directive, idx, id_to_idx, len(steps))
                if nxt == "done":
                    return {
                        "ok": True,
                        "status": "PLAN_COMPLETE",
                        "executed": executed,
                        "trace": trace,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                if nxt == "stop":
                    return {
                        "ok": False,
                        "status": "EXPECT_FAILED",
                        "error": f"Step {idx} ({op}) expect did not match",
                        "failed_step": idx,
                        "fallback_to_llm": True,
                        "executed": executed,
                        "trace": trace,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                idx = int(nxt)
            else:
                trace.append(entry)
                nxt = self._resolve_next(step.get("on_match", "next"), idx, id_to_idx, len(steps))
                if nxt == "done":
                    return {
                        "ok": True,
                        "status": "PLAN_COMPLETE",
                        "executed": executed,
                        "trace": trace,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                if nxt == "stop":
                    return {
                        "ok": False,
                        "status": "STOPPED",
                        "executed": executed,
                        "trace": trace,
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                idx = int(nxt)
