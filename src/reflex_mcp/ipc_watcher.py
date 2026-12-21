"""Kernel Event-Driven File-IPC Watcher Daemon (v1.1.0: kqueue/inotify zero idle CPU, log rotation).

- macOS / BSD: `select.kqueue` EVFILT_VNODE directory watcher (~0.00% idle CPU, <0.3ms wakeup).
- Linux: pure-stdlib `ctypes` `inotify` directory watcher (~0.00% idle CPU, <0.3ms wakeup).
- Windows / fallback: adaptive backoff polling (15ms active -> 250ms idle).
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import os
import select
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from .cdp_track0 import find_devtools_active_port, list_cdp_tabs
from .controller import ReflexController
from .cua import CuaBackgroundExecutor, find_cua_binary
from .events import AsyncEventBus
from .models import CommandRequest, CommandResult, ReflexEvent, ReflexEventType
from .reflex_engine import find_fast_ocr_binary

REFLEX_VERSION = "1.1.0"
MAX_LOG_BYTES = 32 * 1024  # Hard cap: 32 KB forever (no unbounded growth)
KEEP_LOG_LINES = 100
ACTIVE_POLL_S = 0.015
IDLE_POLL_S = 0.250
IDLE_AFTER_S = 3.0
KERNEL_HEARTBEAT_S = 10.0

# Linux inotify constants
_IN_NONBLOCK = 0x800
_IN_CLOEXEC = 0x80000
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100


def _rotate_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[-KEEP_LOG_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def detect_wakeup_backend() -> str:
    if hasattr(select, "kqueue"):
        return "kqueue"
    if sys.platform.startswith("linux"):
        try:
            libc_name = ctypes.util.find_library("c") or "libc.so.6"
            libc = ctypes.CDLL(libc_name)
            if hasattr(libc, "inotify_init1") and hasattr(libc, "inotify_add_watch"):
                return "inotify"
        except OSError:
            pass
    return "poll"


class _DirWakeup:
    """Zero-dependency kernel directory wakeup (kqueue on macOS/BSD, inotify on Linux)."""

    def __init__(self, directory: Path, event: asyncio.Event) -> None:
        self._dir = directory
        self._event = event
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kq: select.kqueue | None = None
        self._dir_fd: int | None = None
        self._inotify_fd: int | None = None
        self._watch_fd: int | None = None
        self._reader_fd: int | None = None
        self.backend: str = "poll"

    def start(self, loop: asyncio.AbstractEventLoop) -> str:
        self._loop = loop
        if hasattr(select, "kqueue"):
            try:
                dir_fd = os.open(str(self._dir), os.O_RDONLY)
                kq = select.kqueue()
                kev = select.kevent(
                    dir_fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME,
                )
                kq.control([kev], 0, 0)
                self._dir_fd = dir_fd
                self._kq = kq
                self._reader_fd = kq.fileno()
                loop.add_reader(self._reader_fd, self._on_kqueue)
                self.backend = "kqueue"
                return self.backend
            except OSError:
                self.close()

        if sys.platform.startswith("linux"):
            try:
                libc_name = ctypes.util.find_library("c") or "libc.so.6"
                libc = ctypes.CDLL(libc_name)
                libc.inotify_init1.argtypes = [ctypes.c_int]
                libc.inotify_init1.restype = ctypes.c_int
                libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
                libc.inotify_add_watch.restype = ctypes.c_int
                fd = int(libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
                if fd >= 0:
                    mask = _IN_MOVED_TO | _IN_CLOSE_WRITE | _IN_CREATE
                    wd = int(libc.inotify_add_watch(fd, os.fsencode(str(self._dir)), mask))
                    if wd >= 0:
                        self._inotify_fd = fd
                        self._watch_fd = wd
                        self._reader_fd = fd
                        loop.add_reader(self._reader_fd, self._on_inotify)
                        self.backend = "inotify"
                        return self.backend
                    os.close(fd)
            except (OSError, AttributeError):
                self.close()

        self.backend = "poll"
        return self.backend

    def _on_kqueue(self) -> None:
        if self._kq is None:
            return
        try:
            events = self._kq.control(None, 8, 0)
            if events:
                self._event.set()
        except OSError:
            pass

    def _on_inotify(self) -> None:
        if self._inotify_fd is None:
            return
        try:
            while True:
                data = os.read(self._inotify_fd, 4096)
                if not data:
                    break
                self._event.set()
        except BlockingIOError:
            pass
        except OSError:
            pass

    def close(self) -> None:
        if self._loop is not None and self._reader_fd is not None:
            try:
                self._loop.remove_reader(self._reader_fd)
            except Exception:
                pass
        self._reader_fd = None
        if self._kq is not None:
            try:
                self._kq.close()
            except OSError:
                pass
            self._kq = None
        if self._dir_fd is not None:
            try:
                os.close(self._dir_fd)
            except OSError:
                pass
            self._dir_fd = None
        if self._inotify_fd is not None:
            try:
                os.close(self._inotify_fd)
            except OSError:
                pass
            self._inotify_fd = None
        self._watch_fd = None
        self._loop = None


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def collect_doctor_report(base_dir: Path | None = None) -> dict[str, Any]:
    """Return compact diagnostic report of local Reflex MCP readiness."""
    root = base_dir or resolve_default_state_dir()
    status_file = root / "turbo_status.json"
    daemon_info: dict[str, Any] = {"running": False, "pid": None, "wakeup": detect_wakeup_backend()}
    if status_file.exists():
        try:
            st = json.loads(status_file.read_text(encoding="utf-8"))
            pid = int(st.get("pid") or 0)
            fresh = (time.time() - float(st.get("ts") or 0)) <= 30.0
            alive = bool(st.get("healthy")) and fresh and _is_pid_alive(pid)
            daemon_info = {
                "running": alive,
                "pid": pid or None,
                "version": st.get("v"),
                "wakeup": st.get("wakeup") or "poll",
            }
        except Exception:
            pass

    cua_bin = find_cua_binary()

    # Native OCR readiness (without forcing slow compile in doctor)
    ocr_info: dict[str, Any]
    if sys.platform == "darwin":
        fast_bin = find_fast_ocr_binary(auto_compile=False)
        swiftc = shutil.which("swiftc")
        ocr_info = {
            "engine": "macos_ane_vision",
            "ready": bool(fast_bin),
            "auto_compile_available": bool(swiftc),
            "path": fast_bin,
        }
    elif sys.platform == "win32":
        ps1 = Path(__file__).resolve().parent / "fast_ocr_win.ps1"
        ocr_info = {
            "engine": "winrt_ocr",
            "ready": ps1.is_file() and bool(shutil.which("powershell")),
            "path": str(ps1) if ps1.is_file() else None,
        }
    else:
        tess = shutil.which("tesseract")
        ocr_info = {
            "engine": "linux_tesseract",
            "ready": bool(tess),
            "path": tess,
        }

    # Chrome CDP probe (fast, non-blocking)
    cdp_info: dict[str, Any]
    try:
        tabs = list_cdp_tabs(port=9222, timeout=0.6)
        cdp_info = {
            "status": "ready",
            "via": tabs[0].get("via", "http") if tabs else "http",
            "tabs": len(tabs),
        }
    except Exception as exc:
        dap = find_devtools_active_port()
        if dap is not None:
            cdp_info = {
                "status": "devtools_active_port",
                "port": dap[0],
                "hint": "Click 'Allow' in Chrome prompt on connect, or launch with --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug",
            }
        else:
            cdp_info = {
                "status": "not_running",
                "hint": str(exc)[:180],
            }

    skills_dir = root / "skills"
    skills_count = len(list(skills_dir.glob("*.json"))) if skills_dir.exists() else 0

    return {
        "version": REFLEX_VERSION,
        "platform": sys.platform,
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "state_dir": str(root),
        "mode": "daemon" if daemon_info["running"] else "in_process_ready",
        "daemon": daemon_info,
        "cua_driver": {"installed": bool(cua_bin), "path": cua_bin},
        "ocr": ocr_info,
        "chrome_cdp": cdp_info,
        "skills_count": skills_count,
    }


class FileIPCWatcher:
    """Watches ~/.reflex-mcp/inbox/*.json with kernel wakeup (kqueue/inotify) & bounded disk."""

    def __init__(
        self,
        base_dir: Path,
        controller: ReflexController,
        bus: AsyncEventBus,
    ) -> None:
        self.base_dir = base_dir
        self.inbox = base_dir / "inbox"
        self.outbox = base_dir / "outbox"
        self.status_file = base_dir / "turbo_status.json"
        self.controller = controller
        self.bus = bus
        self._stop = asyncio.Event()
        self._reload_requested = False
        self._wakeup_backend = detect_wakeup_backend()

    def _prepare_dirs(self) -> None:
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)

    def _status_payload(self, healthy: bool) -> dict[str, object]:
        cua_bin = find_cua_binary()
        return {
            "pid": os.getpid(),
            "healthy": healthy,
            "v": REFLEX_VERSION,
            "platform": sys.platform,
            "wakeup": self._wakeup_backend,
            "cua": cua_bin is not None,
            "state_dir": str(self.base_dir),
            "ts": int(time.time()),
        }

    def _write_status(self, healthy: bool) -> None:
        tmp = self.status_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._status_payload(healthy), ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.status_file)

    def _write_result(self, result: CommandResult) -> None:
        target = self.outbox / f"{result.id}.json"
        tmp = self.outbox / f".{result.id}.tmp"
        tmp.write_text(json.dumps(result.to_dict(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(target)

    def _cleanup_stale(self) -> None:
        """Auto-purge orphaned .json / .tmp files older than 120s so disk stays tiny forever."""
        cutoff = time.time() - 120.0
        for folder in (self.inbox, self.outbox):
            if not folder.exists():
                continue
            for p in folder.iterdir():
                if p.suffix in (".json", ".tmp") and not p.name.startswith("latest_"):
                    try:
                        if p.stat().st_mtime < cutoff:
                            p.unlink(missing_ok=True)
                    except OSError:
                        pass

    async def process_once(self) -> int:
        self._prepare_dirs()
        processed = 0
        for path in sorted(self.inbox.glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                raw_text = path.read_text(encoding="utf-8")
                path.unlink(missing_ok=True)
                raw = json.loads(raw_text)
                req = CommandRequest.from_dict(raw)
            except Exception as exc:
                err_id = path.stem
                self._write_result(CommandResult(id=err_id, ok=False, tier="ipc", error=f"invalid_request: {exc}"))
                processed += 1
                continue

            if req.action == "status":
                self._write_result(CommandResult(id=req.id, ok=True, tier="ipc", data=self._status_payload(True)))
                processed += 1
                continue

            if req.action == "doctor":
                report = await asyncio.to_thread(collect_doctor_report, self.base_dir)
                self._write_result(CommandResult(id=req.id, ok=True, tier="ipc", data=report))
                processed += 1
                continue

            if req.action == "daemon_reload":
                self._write_result(CommandResult(id=req.id, ok=True, tier="ipc", data={"reloading": True, "pid": os.getpid()}))
                self._reload_requested = True
                self._stop.set()
                return processed + 1

            result = await self.controller.handle(req)
            self._write_result(result)
            processed += 1
        return processed

    def request_stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        self._prepare_dirs()
        self._cleanup_stale()
        loop = asyncio.get_running_loop()
        wake_event = asyncio.Event()
        wakeup = _DirWakeup(self.inbox, wake_event)
        self._wakeup_backend = wakeup.start(loop)
        use_kernel = self._wakeup_backend in ("kqueue", "inotify")

        self._write_status(True)
        await self.bus.publish(
            ReflexEvent(
                event_type=ReflexEventType.DAEMON_STARTED,
                detail={"pid": os.getpid(), "v": REFLEX_VERSION, "wakeup": self._wakeup_backend},
            )
        )
        last_activity = time.monotonic()
        last_heartbeat = time.monotonic()
        last_cleanup = time.monotonic()
        try:
            while not self._stop.is_set():
                wake_event.clear()
                n = await self.process_once()
                now = time.monotonic()
                if n > 0:
                    last_activity = now
                if now - last_heartbeat >= KERNEL_HEARTBEAT_S:
                    self._write_status(True)
                    last_heartbeat = now
                if now - last_cleanup >= 60.0:
                    self._cleanup_stale()
                    _rotate_log(self.base_dir / "reflex_events.jsonl")
                    last_cleanup = now
                if self._stop.is_set():
                    break
                if n > 0:
                    continue
                if use_kernel:
                    wait_task = asyncio.create_task(wake_event.wait())
                    stop_task = asyncio.create_task(self._stop.wait())
                    try:
                        _, pending = await asyncio.wait(
                            {wait_task, stop_task},
                            timeout=KERNEL_HEARTBEAT_S,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                    finally:
                        for t in (wait_task, stop_task):
                            if not t.done():
                                t.cancel()
                else:
                    sleep_s = ACTIVE_POLL_S if (now - last_activity) < IDLE_AFTER_S else IDLE_POLL_S
                    try:
                        await asyncio.wait_for(self._stop.wait(), timeout=sleep_s)
                    except asyncio.TimeoutError:
                        pass
        finally:
            wakeup.close()
            self._write_status(False)
            await self.bus.publish(ReflexEvent(event_type=ReflexEventType.DAEMON_STOPPED, detail={"pid": os.getpid()}))
            if self._reload_requested:
                os.execv(sys.executable, [sys.executable, "-m", "reflex_mcp"])


def resolve_default_state_dir() -> Path:
    for env_key in ("REFLEX_HOME", "FREEFALL_HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val)
    reflex_dir = Path.home() / ".reflex-mcp"
    if (reflex_dir / "turbo_status.json").exists():
        return reflex_dir
    legacy_dir = Path.home() / ".freefall"
    if (legacy_dir / "turbo_status.json").exists():
        return legacy_dir
    return reflex_dir


def build_default_controller(
    base_dir: Path | None = None,
    bus: AsyncEventBus | None = None,
) -> tuple[ReflexController, AsyncEventBus]:
    root = base_dir or resolve_default_state_dir()
    event_bus = bus or AsyncEventBus()
    log_path = root / "reflex_events.jsonl"
    _rotate_log(log_path)

    def _log_event(ev: ReflexEvent) -> None:
        if ev.event_type in (ReflexEventType.COMMAND_RECEIVED, ReflexEventType.COMMAND_ROUTED):
            return
        try:
            root.mkdir(parents=True, exist_ok=True)
            line = json.dumps({
                "ts": int(ev.timestamp),
                "t": ev.event_type.value,
                "tier": ev.tier,
                "act": ev.action,
                "d": ev.detail,
            }, ensure_ascii=False)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            _rotate_log(log_path)
        except Exception:
            pass

    event_bus.subscribe(None, _log_event)
    cua = CuaBackgroundExecutor(outbox_dir=root / "outbox", event_bus=event_bus)

    if sys.platform == "darwin":
        from .executors import AccessibilityExecutor, NativeMacExecutor
        executors: list[Any] = [cua, NativeMacExecutor(), AccessibilityExecutor()]
    else:
        executors = [cua]

    return ReflexController(executors=executors, event_bus=event_bus), event_bus


def build_default_watcher(base_dir: Path | None = None) -> FileIPCWatcher:
    root = base_dir or resolve_default_state_dir()
    controller, bus = build_default_controller(base_dir=root)
    return FileIPCWatcher(base_dir=root, controller=controller, bus=bus)
