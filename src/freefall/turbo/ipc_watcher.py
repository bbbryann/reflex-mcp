"""Event-Driven File-IPC Watcher Daemon (v4.0-lean: Adaptive Backoff, Log Rotation, Cua-First)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from .controller import TurboController
from .cua import CuaBackgroundExecutor, find_cua_binary
from .events import AsyncEventBus
from .models import CommandRequest, CommandResult, TurboEvent, TurboEventType

TURBO_VERSION = "5.0-reflex"
MAX_LOG_BYTES = 32 * 1024  # Hard cap: 32 KB forever (no unbounded growth)
KEEP_LOG_LINES = 100
ACTIVE_POLL_S = 0.015
IDLE_POLL_S = 0.120
IDLE_AFTER_S = 4.0


def _rotate_log(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            path.write_text("\n".join(lines[-KEEP_LOG_LINES:]) + "\n", encoding="utf-8")
    except OSError:
        pass


class FileIPCWatcher:
    """Watches ~/.freefall/inbox/*.json with adaptive idle backoff & bounded disk footprint."""

    def __init__(
        self,
        base_dir: Path,
        controller: TurboController,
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

    def _prepare_dirs(self) -> None:
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)

    def _status_payload(self, healthy: bool) -> dict[str, object]:
        cua_bin = find_cua_binary()
        return {
            "pid": os.getpid(),
            "healthy": healthy,
            "v": TURBO_VERSION,
            "platform": sys.platform,
            "cua": cua_bin is not None,
            "freefall_sock": (self.base_dir / "control-8765.sock").exists(),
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
        self._write_status(True)
        await self.bus.publish(TurboEvent(event_type=TurboEventType.DAEMON_STARTED, detail={"pid": os.getpid(), "v": TURBO_VERSION}))
        last_activity = time.monotonic()
        last_heartbeat = time.monotonic()
        last_cleanup = time.monotonic()
        try:
            while not self._stop.is_set():
                n = await self.process_once()
                now = time.monotonic()
                if n > 0:
                    last_activity = now
                if now - last_heartbeat >= 10.0:
                    self._write_status(True)
                    last_heartbeat = now
                if now - last_cleanup >= 60.0:
                    self._cleanup_stale()
                    _rotate_log(self.base_dir / "turbo_events.jsonl")
                    last_cleanup = now
                sleep_s = ACTIVE_POLL_S if (now - last_activity) < IDLE_AFTER_S else IDLE_POLL_S
                await asyncio.sleep(sleep_s)
        finally:
            self._write_status(False)
            await self.bus.publish(TurboEvent(event_type=TurboEventType.DAEMON_STOPPED, detail={"pid": os.getpid()}))
            if self._reload_requested:
                os.execv(sys.executable, [sys.executable, "-m", "freefall.turbo"])


def build_default_watcher(base_dir: Path | None = None) -> FileIPCWatcher:
    env_home = os.environ.get("FREEFALL_HOME", "").strip()
    root = base_dir or (Path(env_home) if env_home else (Path.home() / ".freefall"))
    bus = AsyncEventBus()
    log_path = root / "turbo_events.jsonl"
    _rotate_log(log_path)

    def _log_event(ev: TurboEvent) -> None:
        # Log only lifecycle & final command outcomes (cuts log size by ~66%)
        if ev.event_type in (TurboEventType.COMMAND_RECEIVED, TurboEventType.COMMAND_ROUTED):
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

    bus.subscribe(None, _log_event)
    cua = CuaBackgroundExecutor(outbox_dir=root / "outbox")

    # Cross-platform OS guard: only register macOS-specific AppleScript/AX/Unix-sock executors on darwin.
    if sys.platform == "darwin":
        from .executors import AccessibilityExecutor, FreefallVisionExecutor, NativeMacExecutor

        native = NativeMacExecutor()
        ax = AccessibilityExecutor()
        vision = FreefallVisionExecutor(
            socket_path=str(root / "control-8765.sock"),
            outbox_dir=root / "outbox",
        )
        executors: list = [cua, native, ax, vision]
        try:
            from .skills import SkillExecutor

            draw_pad = Path(__file__).resolve().parents[3] / "draw_pad.html"
            skills = SkillExecutor(base_dir=root, native=native, vision=vision, draw_pad_path=draw_pad)
            executors.insert(0, skills)
        except ImportError:
            pass
    else:
        executors = [cua]

    # Cua (Rust daemon, zero focus-steal) takes priority over slow JXA for list_apps & all bg_* ops!
    controller = TurboController(executors=executors, event_bus=bus)
    return FileIPCWatcher(base_dir=root, controller=controller, bus=bus)
