"""Tier 2.5: Ultra-Lean Cua Driver Background Executor (v4.1-noca-lean).

Features:
- Persistent session ("reflex") so element_token & screenshots stay valid across calls.
- NOCA-inspired Observation-Bound Actions: `bg_see` emits a compact `state_id`;
  mutating actions accepting `state_id` auto-resolve the target AND run a fast live
  preflight (window existence, bounds, title, visibility, space) before acting.
- NOCA-inspired Reconciliation Guard: timed-out mutating actions mark the target
  UNCERTAIN (never blind-retried) and block further mutations until `bg_see` runs.
- `dry_run=true` support on mutating actions for zero-side-effect preflight checks.
- Hard-bounded in-memory caches (<8 KB RAM) and token-saving compact outputs.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .build_mono_cursor import apply_mono_cursor
from .cdp_track0 import list_cdp_tabs, run_cdp_batch
from .events import EventBus
from .models import CommandRequest, CommandResult, ReflexEvent, ReflexEventType
from .reflex_engine import BranchingPlanRunner, DEFAULT_MAX_STEPS, HumanYieldWatchdog, ProbeContext, pixel_roi_hash, run_ane_ocr
from .skill_runner import CompiledSkillStore

DEFAULT_SESSION = "reflex"
STATE_TTL_S = 180.0
MAX_STATES = 24
MAX_UNCERTAIN = 16
BOUNDS_TOLERANCE_PX = 2

MUTATING_CUA_TOOLS = frozenset({
    "click",
    "double_click",
    "right_click",
    "type_text",
    "press_key",
    "hotkey",
    "invoke_menu",
    "drag",
    "scroll",
})


class GuardError(RuntimeError):
    """Structured safety/guard refusal with a compact machine-readable code."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = detail or {}


@dataclass(frozen=True, slots=True)
class _StateRecord:
    state_id: str
    target: dict[str, Any]
    app_name: str
    title: str
    bounds: tuple[int, int, int, int] | None  # (x, y, w, h)
    is_on_screen: bool
    on_current_space: bool
    created_at: float


def find_cua_binary() -> str | None:
    """Locate the official cua-driver binary on macOS, Windows, or Linux."""
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            str(Path.home() / ".local" / "bin" / "cua-driver.exe"),
            str(Path(local_app) / "cua-driver" / "cua-driver.exe") if local_app else "",
            str(Path(local_app) / "Programs" / "cua-driver" / "cua-driver.exe") if local_app else "",
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
        return shutil.which("cua-driver.exe") or shutil.which("cua-driver")

    candidates = [
        str(Path.home() / ".local" / "bin" / "cua-driver"),
        "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
        "/opt/homebrew/bin/cua-driver",
        "/usr/local/bin/cua-driver",
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("cua-driver")


def _as_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    return bool(val)


def _parse_bounds(win: dict[str, Any] | None) -> tuple[int, int, int, int] | None:
    if not isinstance(win, dict):
        return None
    b = win.get("bounds")
    if not isinstance(b, dict):
        return None
    try:
        return (
            round(float(b.get("x", 0))),
            round(float(b.get("y", 0))),
            round(float(b.get("width", 0))),
            round(float(b.get("height", 0))),
        )
    except (TypeError, ValueError):
        return None


def _target_key(target: dict[str, Any]) -> str:
    if target.get("kind") == "window":
        pid = target.get("pid")
        wid = target.get("window_id")
        return f"w:{pid}:{wid}" if wid is not None else f"p:{pid}"
    return f"d:{target.get('display_id', 'primary')}"


def _make_state_id(
    target: dict[str, Any],
    title: str,
    bounds: tuple[int, int, int, int] | None,
    snapshot_id: str,
    element_count: Any,
) -> str:
    sig = f"{_target_key(target)}|{title}|{bounds}|{snapshot_id}|{element_count}".encode("utf-8")
    return "st_" + hashlib.blake2b(sig, digest_size=4).hexdigest()


class CuaBackgroundExecutor:
    """Tier 2.5: Primary zero-focus-steal, zero-mouse-steal macOS executor (Rust daemon)."""

    tier_name = "tier2_cua"
    ACTIONS = frozenset({
        "cua",
        "list_apps",
        "bg_status",
        "bg_windows",
        "bg_see",
        "bg_click",
        "bg_type",
        "bg_menu",
        "bg_launch",
        "bg_act",
        "bg_trim",
        "bg_plan",
        "bg_ocr",
        "bg_cursor",
        "skill_save",
        "skill_run",
        "skill_list",
        "skill_delete",
        "cdp_tabs",
        "cdp_batch",
    })

    def __init__(
        self,
        outbox_dir: Path | None = None,
        session: str = DEFAULT_SESSION,
        event_bus: EventBus | None = None,
    ) -> None:
        self._outbox_dir = outbox_dir or (Path.home() / ".reflex-mcp" / "outbox")
        self._session = session
        self._bus = event_bus
        self._states: dict[str, _StateRecord] = {}
        self._uncertain: dict[str, dict[str, Any]] = {}
        self._skills = CompiledSkillStore(skills_dir=self._outbox_dir.parent / "skills")

    async def _emit(self, event_type: ReflexEventType, action: str, detail: dict[str, Any]) -> None:
        if self._bus is not None:
            await self._bus.publish(
                ReflexEvent(event_type=event_type, tier=self.tier_name, action=action, detail=detail)
            )

    def can_handle(self, action: str) -> bool:
        return action in self.ACTIONS

    async def _run(self, *args: str, timeout: float = 20.0) -> tuple[int, str, str]:
        binary = find_cua_binary()
        if not binary:
            raise RuntimeError(
                "cua-driver not installed. Run: /bin/bash -c \"$(curl -fsSL https://cua.ai/driver/install.sh)\""
            )
        proc = await asyncio.create_subprocess_exec(
            binary,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return -1, "", f"cua-driver timeout ({timeout}s)"
        return (
            proc.returncode or 0,
            out.decode("utf-8", errors="replace").strip(),
            err.decode("utf-8", errors="replace").strip(),
        )

    async def _call_tool(
        self,
        tool: str,
        args: dict[str, Any] | None = None,
        timeout: float = 20.0,
        use_session: bool = True,
        mutating: bool = False,
        target: dict[str, Any] | None = None,
    ) -> Any:
        payload = dict(args or {})
        if use_session and "session" not in payload:
            payload["session"] = self._session
        cmd = ["call", tool]
        if payload:
            cmd.append(json.dumps(payload, ensure_ascii=False))
        rc, out, err = await self._run(*cmd, timeout=timeout)
        if rc == -1 and mutating:
            tkey = _target_key(target or payload.get("target") or {})
            self._record_uncertain(tkey, tool)
            raise GuardError(
                "UNCERTAIN",
                f"{tool} timed out after dispatch — do not blind-retry; run bg_see first",
                {"reconcile": "bg_see", "tool": tool, "target": tkey},
            )
        if rc != 0:
            # Retry once without session if a read-only tool rejects unknown `session` arg
            if use_session and "unknown argument" in (err + out) and "session" in (err + out):
                return await self._call_tool(
                    tool, args, timeout=timeout, use_session=False, mutating=mutating, target=target
                )
            raise RuntimeError(err or out or f"cua-driver call {tool} failed (rc={rc})")
        if not out:
            return {"ok": True}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"text": out}

    def _remember_state(self, rec: _StateRecord) -> None:
        self._states.pop(rec.state_id, None)
        self._states[rec.state_id] = rec
        while len(self._states) > MAX_STATES:
            oldest = next(iter(self._states))
            self._states.pop(oldest, None)

    def _record_uncertain(self, tkey: str, action: str) -> None:
        self._uncertain.pop(tkey, None)
        self._uncertain[tkey] = {"action": action, "ts": int(time.time())}
        while len(self._uncertain) > MAX_UNCERTAIN:
            oldest = next(iter(self._uncertain))
            self._uncertain.pop(oldest, None)

    def _clear_uncertain(self, target: dict[str, Any]) -> None:
        self._uncertain.pop(_target_key(target), None)
        if target.get("kind") == "window" and target.get("pid") is not None:
            pid = target["pid"]
            self._uncertain.pop(f"p:{pid}", None)
            if target.get("window_id") is None:
                prefix = f"w:{pid}:"
                for k in [k for k in self._uncertain if k.startswith(prefix)]:
                    self._uncertain.pop(k, None)

    def _check_uncertain(self, target: dict[str, Any], force: bool = False) -> None:
        if force:
            self._clear_uncertain(target)
            return
        tkey = _target_key(target)
        pending = self._uncertain.get(tkey)
        if pending is None and target.get("kind") == "window" and target.get("pid") is not None:
            pid = target["pid"]
            pending = self._uncertain.get(f"p:{pid}")
            if pending is None and target.get("window_id") is None:
                prefix = f"w:{pid}:"
                for k, v in self._uncertain.items():
                    if k.startswith(prefix):
                        pending = v
                        break
        if pending:
            raise GuardError(
                "UNCERTAIN_PENDING",
                f"previous {pending['action']} outcome unknown — run bg_see first (or pass force=true)",
                {"reconcile": "bg_see", "pending": pending},
            )

    async def _fetch_window_meta(self, pid: int, wid: int | None) -> dict[str, Any] | None:
        raw = await self._call_tool("list_windows", {"pid": pid}, use_session=False)
        windows = _extract_list(raw, ("windows", "items", "result", "data"))
        if wid is not None:
            for w in windows:
                w_wid = w.get("window_id") if w.get("window_id") is not None else w.get("id")
                try:
                    if w_wid is not None and int(w_wid) == int(wid):
                        return w
                except (TypeError, ValueError):
                    continue
            return None
        windows.sort(key=lambda w: (not bool(w.get("is_on_screen")), not bool(w.get("title"))))
        return windows[0] if windows else None

    async def _preflight_state(self, state_id: str, strict: bool = True) -> dict[str, Any]:
        """Verify observation-bound state_id against live window state before mutating."""
        rec = self._states.get(state_id)
        if rec is None:
            raise GuardError("STALE_STATE", f"unknown state_id '{state_id}' — call bg_see first", {"reconcile": "bg_see"})
        age = time.monotonic() - rec.created_at
        if age > STATE_TTL_S:
            self._states.pop(state_id, None)
            raise GuardError(
                "STALE_STATE",
                f"state_id '{state_id}' expired ({int(age)}s > {int(STATE_TTL_S)}s) — call bg_see again",
                {"reconcile": "bg_see"},
            )
        if rec.target.get("kind") != "window":
            return dict(rec.target)

        live = await self._fetch_window_meta(int(rec.target["pid"]), rec.target.get("window_id"))
        if live is None:
            self._states.pop(state_id, None)
            raise GuardError("STALE_STATE", "target window no longer exists — call bg_see again", {"reconcile": "bg_see"})

        live_on_screen = bool(live.get("is_on_screen", True))
        live_on_space = bool(live.get("on_current_space", True))
        if rec.is_on_screen and not live_on_screen:
            raise GuardError("STALE_STATE", "target window is no longer on screen — call bg_see again", {"reconcile": "bg_see"})
        if rec.on_current_space and not live_on_space:
            raise GuardError("STALE_STATE", "target window moved off current space — call bg_see again", {"reconcile": "bg_see"})

        live_bounds = _parse_bounds(live)
        if rec.bounds and live_bounds:
            if any(abs(a - b) > BOUNDS_TOLERANCE_PX for a, b in zip(rec.bounds, live_bounds)):
                raise GuardError(
                    "STALE_STATE",
                    f"window geometry changed {rec.bounds} -> {live_bounds} — call bg_see again",
                    {"reconcile": "bg_see", "was": rec.bounds, "now": live_bounds},
                )

        if strict:
            live_title = str(live.get("title") or live.get("name") or "")
            if live_title != rec.title:
                raise GuardError(
                    "STALE_STATE",
                    f"window title changed {rec.title!r} -> {live_title!r} — call bg_see again",
                    {"reconcile": "bg_see", "was": rec.title, "now": live_title},
                )

        return dict(rec.target)

    async def _resolve_target_with_meta(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        if isinstance(params.get("target"), dict):
            return dict(params["target"]), None
        if "pid" in params:
            t: dict[str, Any] = {"kind": "window", "pid": int(params["pid"])}
            if params.get("window_id") is not None:
                t["window_id"] = int(params["window_id"])
            return t, None

        app = str(params.get("app", "")).strip().lower()
        title_filter = str(params.get("title", "")).strip().lower()
        if not app and not title_filter:
            return {"kind": "desktop", "display_id": "primary"}, None

        raw = await self._call_tool("list_windows", {}, use_session=False)
        windows = _extract_list(raw, ("windows", "items", "result", "data"))
        # Prefer on-screen windows with non-empty titles
        windows.sort(key=lambda w: (not bool(w.get("is_on_screen")), not bool(w.get("title"))))
        for w in windows:
            w_app = str(w.get("app_name") or w.get("owner_name") or w.get("app") or "").lower()
            w_title = str(w.get("title") or w.get("name") or "").lower()
            if app and app not in w_app and app not in w_title:
                continue
            if title_filter and title_filter not in w_title:
                continue
            pid = w.get("pid") if w.get("pid") is not None else w.get("owner_pid")
            wid = w.get("window_id") if w.get("window_id") is not None else w.get("id")
            if pid is not None:
                res: dict[str, Any] = {"kind": "window", "pid": int(pid)}
                if wid is not None:
                    res["window_id"] = int(wid)
                return res, w
        raise RuntimeError(f"No window matched app='{params.get('app', '')}' title='{params.get('title', '')}'")

    async def _resolve_mutating_target(self, params: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Resolve target for mutating ops; runs state_id preflight & uncertain guard."""
        state_id = str(params.get("state_id", "")).strip()
        preflighted = False
        if state_id:
            strict = _as_bool(params.get("strict"), True)
            target = await self._preflight_state(state_id, strict=strict)
            preflighted = True
        else:
            target, _ = await self._resolve_target_with_meta(params)
        self._check_uncertain(target, force=_as_bool(params.get("force"), False))
        return target, preflighted

    async def execute(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        try:
            handler = getattr(self, f"_do_{req.action}")
            data = await handler(req.params)
            if not isinstance(data, dict):
                data = {"result": data}
            return CommandResult(
                id=req.id,
                ok=True,
                tier=self.tier_name,
                data=data,
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        except GuardError as exc:
            return CommandResult(
                id=req.id,
                ok=False,
                tier=self.tier_name,
                data={"code": exc.code, **exc.detail},
                error=str(exc),
                duration_ms=int((time.monotonic() - t0) * 1000),
            )
        except Exception as exc:
            return CommandResult(
                id=req.id,
                ok=False,
                tier=self.tier_name,
                error=str(exc),
                duration_ms=int((time.monotonic() - t0) * 1000),
            )

    async def _do_list_apps(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fast Rust replacement for 861ms JXA list_apps (~98% fewer tokens)."""
        raw = await self._call_tool("list_apps", {}, use_session=False)
        apps = _extract_list(raw, ("apps", "items", "result", "data"))
        show_all = _as_bool(params.get("all"), False)
        running = []
        for a in apps:
            if not show_all and not a.get("running"):
                continue
            name = a.get("name") or a.get("app_name") or ""
            if name:
                running.append(name)
        return {"count": len(running), "apps": sorted(set(running))}

    async def _do_cua(self, params: dict[str, Any]) -> Any:
        tool = str(params.get("tool", "")).strip()
        if not tool:
            raise ValueError("Missing 'tool'")
        tool_args = params.get("args") or {}
        if not isinstance(tool_args, dict):
            raise ValueError("'args' must be a JSON object")
        is_mut = tool in MUTATING_CUA_TOOLS
        target = tool_args.get("target") if isinstance(tool_args.get("target"), dict) else None
        if is_mut and target:
            self._check_uncertain(target, force=_as_bool(params.get("force"), False))
        return await self._call_tool(
            tool,
            tool_args,
            timeout=float(params.get("timeout", 25.0)),
            use_session=_as_bool(params.get("use_session"), True),
            mutating=is_mut,
            target=target,
        )

    async def _do_bg_status(self, _params: dict[str, Any]) -> dict[str, Any]:
        binary = find_cua_binary()
        if not binary:
            return {"installed": False, "app_bundle": os.path.isdir("/Applications/CuaDriver.app")}
        _, ver, _ = await self._run("--version", timeout=5.0)
        rc_s, st, st_err = await self._run("status", timeout=5.0)
        rc_p, perm, perm_err = await self._run("permissions", "status", timeout=5.0)
        _, tel, _ = await self._run("telemetry", "status", timeout=5.0)
        return {
            "installed": True,
            "version": ver.replace("cua-driver ", ""),
            "daemon_ok": rc_s == 0,
            "permissions_ok": rc_p == 0,
            "telemetry": tel.strip().splitlines()[0] if tel else "unknown",
            "session": self._session,
            "states_cached": len(self._states),
            "uncertain_pending": len(self._uncertain),
            "permissions": perm or perm_err,
        }

    async def _do_bg_trim(self, _params: dict[str, Any]) -> dict[str, Any]:
        """Maintenance: disable telemetry, prune stale outbox files & expired state cache."""
        out: dict[str, Any] = {}
        rc, t_out, t_err = await self._run("telemetry", "disable", timeout=5.0)
        out["telemetry_disabled"] = rc == 0
        out["telemetry_msg"] = (t_out or t_err)[:120]
        now_m = time.monotonic()
        expired = [k for k, v in self._states.items() if now_m - v.created_at > STATE_TTL_S]
        for k in expired:
            self._states.pop(k, None)
        out["expired_states_pruned"] = len(expired)
        removed = 0
        if self._outbox_dir.exists():
            cutoff = time.time() - 60.0
            for p in self._outbox_dir.glob("*.json"):
                try:
                    if p.stat().st_mtime < cutoff:
                        p.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
        out["stale_outbox_removed"] = removed
        return out

    async def _do_bg_windows(self, params: dict[str, Any]) -> dict[str, Any]:
        """Ultra-compact window list (~8.5x fewer tokens than raw Cua output)."""
        call_args: dict[str, Any] = {}
        if "pid" in params:
            call_args["pid"] = int(params["pid"])
        raw = await self._call_tool("list_windows", call_args, use_session=False)
        windows = _extract_list(raw, ("windows", "items", "result", "data"))
        app_filter = str(params.get("app", "")).strip().lower()
        show_all = _as_bool(params.get("all"), False)

        compact: list[dict[str, Any]] = []
        for w in windows:
            app = str(w.get("app_name") or w.get("owner_name") or w.get("app") or "")
            title = str(w.get("title") or w.get("name") or "")
            on_screen = bool(w.get("is_on_screen", True))
            if app_filter and app_filter not in app.lower() and app_filter not in title.lower():
                continue
            if not show_all and not on_screen and not title:
                continue
            entry: dict[str, Any] = {
                "wid": w.get("window_id") if w.get("window_id") is not None else w.get("id"),
                "pid": w.get("pid") if w.get("pid") is not None else w.get("owner_pid"),
                "app": app,
            }
            if title:
                entry["title"] = title[:60]
            if not on_screen:
                entry["hidden"] = True
            compact.append(entry)
        return {"n": len(compact), "w": compact[:30]}

    async def _do_bg_see(self, params: dict[str, Any]) -> dict[str, Any]:
        """Token-lean window/desktop inspection; emits observation-bound `state_id`."""
        target, win_meta = await self._resolve_target_with_meta(params)
        target = dict(target)
        if target.get("kind") == "window" and win_meta is None:
            win_meta = await self._fetch_window_meta(int(target["pid"]), target.get("window_id"))
            if win_meta and "window_id" not in target:
                wid = win_meta.get("window_id") if win_meta.get("window_id") is not None else win_meta.get("id")
                if wid is not None:
                    target["window_id"] = int(wid)

        want_shot = _as_bool(params.get("screenshot", params.get("include_screenshot")), False)
        want_tree = _as_bool(params.get("tree", params.get("include_accessibility_tree")), True)
        is_window = target.get("kind") == "window"
        call_args: dict[str, Any] = {}
        if is_window:
            call_args["include_screenshot"] = want_shot
            call_args["include_accessibility_tree"] = want_tree
            call_args["pid"] = target["pid"]
            if "window_id" in target:
                call_args["window_id"] = target["window_id"]
            if "max_depth" in params:
                call_args["max_depth"] = int(params["max_depth"])
            if "query" in params:
                call_args["query"] = str(params["query"])
        elif "max_image_dimension" in params:
            call_args["max_image_dimension"] = int(params["max_image_dimension"])

        shot_path: Path | None = None
        if want_shot:
            self._outbox_dir.mkdir(parents=True, exist_ok=True)
            shot_path = self._outbox_dir / "latest_bg.jpg"
            call_args["screenshot_out_file"] = str(shot_path)

        tool_name = "get_window_state" if is_window else "get_desktop_state"
        res = await self._call_tool(tool_name, call_args, use_session=True)

        # Fresh observation reconciles any prior uncertain action on this target
        self._clear_uncertain(target)

        title = str((win_meta or {}).get("title") or (win_meta or {}).get("name") or "")
        app_name = str((res.get("app_name") if isinstance(res, dict) else None) or (win_meta or {}).get("app_name") or "")
        bounds = _parse_bounds(win_meta)
        snap_id = str(res.get("snapshot_id", "")) if isinstance(res, dict) else ""
        elem_cnt = res.get("element_count") if isinstance(res, dict) else None
        state_id = _make_state_id(target, title, bounds, snap_id, elem_cnt)

        self._remember_state(
            _StateRecord(
                state_id=state_id,
                target=dict(target),
                app_name=app_name,
                title=title,
                bounds=bounds,
                is_on_screen=bool((win_meta or {}).get("is_on_screen", True)),
                on_current_space=bool((win_meta or {}).get("on_current_space", True)),
                created_at=time.monotonic(),
            )
        )

        out: dict[str, Any] = {"state_id": state_id, "pid": target.get("pid"), "wid": target.get("window_id")}
        if isinstance(res, dict):
            # Keep only high-signal fields; drop verbose counters & base64 blobs
            for k in ("app_name", "snapshot_id", "element_count", "tree_markdown", "elements", "text"):
                if k in res and res[k] is not None:
                    out[k] = res[k]
            for k in ("screenshot", "image", "jpeg", "png"):
                v = res.get(k)
                if isinstance(v, str) and len(v) > 256:
                    self._outbox_dir.mkdir(parents=True, exist_ok=True)
                    shot_path = shot_path or (self._outbox_dir / "latest_bg.jpg")
                    try:
                        shot_path.write_bytes(base64.b64decode(v))
                    except Exception:
                        pass
        else:
            out["state"] = res
        if shot_path and shot_path.exists():
            out["screen"] = str(shot_path)
            out["bytes"] = shot_path.stat().st_size
        return out

    async def _do_bg_click(self, params: dict[str, Any]) -> dict[str, Any]:
        target, preflighted = await self._resolve_mutating_target(params)
        mode = str(params.get("delivery_mode", "background"))
        button = str(params.get("button", "left")).lower()
        clicks = int(params.get("clicks", 1))
        tool = "right_click" if button == "right" else ("double_click" if clicks >= 2 else "click")

        call_args: dict[str, Any] = {"target": target, "delivery_mode": mode}
        if "element_token" in params:
            call_args["element_token"] = str(params["element_token"])
        elif "x" in params and "y" in params:
            call_args["x"] = int(params["x"])
            call_args["y"] = int(params["y"])
        else:
            raise ValueError("bg_click requires 'element_token' or 'x' & 'y'")
        if "modifier" in params:
            call_args["modifier"] = params["modifier"]
        if _as_bool(params.get("dry_run"), False):
            return {"dry_run": True, "preflight": preflighted, "tool": tool, "args": call_args}
        res = await self._call_tool(tool, call_args, use_session=True, mutating=True, target=target)
        out: dict[str, Any] = {"tool": tool, "pid": target.get("pid"), "wid": target.get("window_id"), "res": res}
        if preflighted:
            out["preflight"] = True
        return out

    async def _do_bg_type(self, params: dict[str, Any]) -> dict[str, Any]:
        target, preflighted = await self._resolve_mutating_target(params)
        mode = str(params.get("delivery_mode", "background"))
        planned: list[tuple[str, dict[str, Any]]] = []
        if "hotkey" in params:
            hk = params["hotkey"]
            keys = hk if isinstance(hk, list) else [k.strip() for k in str(hk).split("+") if k.strip()]
            planned.append(("hotkey", {"target": target, "keys": keys, "delivery_mode": mode}))
        elif "key" in params:
            planned.append(("press_key", {"target": target, "key": str(params["key"]), "delivery_mode": mode}))
        elif "text" in params:
            call_args: dict[str, Any] = {"target": target, "text": str(params["text"]), "delivery_mode": mode}
            if "element_token" in params:
                call_args["element_token"] = str(params["element_token"])
            planned.append(("type_text", call_args))
            if _as_bool(params.get("submit"), False):
                planned.append(("press_key", {"target": target, "key": "Return", "delivery_mode": mode}))
        else:
            raise ValueError("bg_type requires 'text', 'key', or 'hotkey'")

        if _as_bool(params.get("dry_run"), False):
            return {"dry_run": True, "preflight": preflighted, "calls": [{"tool": t, "args": a} for t, a in planned]}

        results: list[Any] = []
        for tool_name, call_args in planned:
            results.append(await self._call_tool(tool_name, call_args, mutating=True, target=target))
        out: dict[str, Any] = {"pid": target.get("pid"), "wid": target.get("window_id"), "res": results}
        if preflighted:
            out["preflight"] = True
        return out

    async def _do_bg_menu(self, params: dict[str, Any]) -> dict[str, Any]:
        target, preflighted = await self._resolve_mutating_target(params)
        path = params.get("path") or params.get("menu")
        if isinstance(path, str):
            path = [p.strip() for p in path.split(">") if p.strip()]
        if not isinstance(path, list) or not path:
            raise ValueError("bg_menu requires 'path'")
        call_args: dict[str, Any] = {"menu_path": path}
        if target.get("kind") == "window":
            call_args["pid"] = target["pid"]
        if _as_bool(params.get("dry_run"), False):
            return {"dry_run": True, "preflight": preflighted, "tool": "invoke_menu", "args": call_args}
        res = await self._call_tool("invoke_menu", call_args, use_session=True, mutating=True, target=target)
        out: dict[str, Any] = {"path": path, "res": res}
        if preflighted:
            out["preflight"] = True
        return out

    async def _do_bg_launch(self, params: dict[str, Any]) -> dict[str, Any]:
        app = str(params.get("app") or params.get("name") or "").strip()
        if not app:
            raise ValueError("bg_launch requires 'app'")
        return {"app": app, "res": await self._call_tool("launch_app", {"app_name": app}, use_session=False)}

    async def _do_bg_act(self, params: dict[str, Any]) -> dict[str, Any]:
        steps = params.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("bg_act requires non-empty 'steps'")
        target, preflighted = await self._resolve_mutating_target(params)
        if _as_bool(params.get("dry_run"), False):
            return {"dry_run": True, "preflight": preflighted, "pid": target.get("pid"), "wid": target.get("window_id"), "steps": len(steps)}
        out: list[dict[str, Any]] = []
        for idx, step in enumerate(steps):
            op = str(step.get("op") or step.get("action") or "").strip()
            merged = {**step, "target": target}
            if op == "wait":
                await asyncio.sleep(float(step.get("seconds", 0.3)))
                out.append({"i": idx, "op": "wait", "ok": True})
            elif op == "click":
                out.append({"i": idx, "op": op, "d": await self._do_bg_click(merged)})
            elif op in ("type", "key", "hotkey"):
                out.append({"i": idx, "op": op, "d": await self._do_bg_type(merged)})
            elif op == "menu":
                out.append({"i": idx, "op": op, "d": await self._do_bg_menu(merged)})
            elif op == "see":
                out.append({"i": idx, "op": op, "d": await self._do_bg_see(merged)})
            else:
                tool_args = {k: v for k, v in step.items() if k not in ("op", "action")}
                tool_args.setdefault("target", target)
                out.append({"i": idx, "op": op, "d": await self._call_tool(op, tool_args, mutating=True, target=target)})
        res: dict[str, Any] = {"pid": target.get("pid"), "wid": target.get("window_id"), "steps": out}
        if preflighted:
            res["preflight"] = True
        return res

    async def _dispatch_plan_step(self, step: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
        op = str(step.get("op") or step.get("action") or "").strip().lower()
        merged = {**step, "target": target}
        if op in ("click", "double_click", "right_click"):
            if op == "double_click":
                merged["clicks"] = 2
            elif op == "right_click":
                merged["button"] = "right"
            return await self._do_bg_click(merged)
        if op in ("type", "key", "hotkey"):
            return await self._do_bg_type(merged)
        if op == "menu":
            return await self._do_bg_menu(merged)
        if op == "see":
            return await self._do_bg_see(merged)
        if op == "cdp_batch":
            return await asyncio.to_thread(
                run_cdp_batch,
                step.get("steps", []),
                step.get("ws_url"),
                int(step.get("port", 9222)),
                str(step.get("url_contains", "")),
                str(step.get("title_contains", "")),
            )
        tool_args = {k: v for k, v in step.items() if k not in ("op", "action", "id", "expect", "on_match", "on_mismatch")}
        tool_args.setdefault("target", target)
        return await self._call_tool(op, tool_args, mutating=True, target=target)

    async def _make_plan_probes(self, target: dict[str, Any]) -> ProbeContext:
        async def _title_fn() -> str:
            if target.get("kind") != "window" or target.get("pid") is None:
                return ""
            meta = await self._fetch_window_meta(int(target["pid"]), target.get("window_id"))
            return str((meta or {}).get("title") or (meta or {}).get("name") or "")

        async def _ocr_fn(
            image_path: str | None = None,
            screen_rect: tuple[int, int, int, int] | None = None,
            roi: tuple[int, int, int, int] | None = None,
            accurate: bool = True,
        ) -> dict[str, Any]:
            img = image_path
            srect = screen_rect
            eff_roi = roi
            if not img and not srect:
                see_res = await self._do_bg_see({"target": target, "screenshot": True, "tree": False})
                img = see_res.get("screen")
            elif not img and srect:
                see_res = await self._do_bg_see({"target": target, "screenshot": True, "tree": False})
                img = see_res.get("screen")
                if img and not eff_roi:
                    eff_roi = srect
                    srect = None
            return await asyncio.to_thread(run_ane_ocr, img, srect, eff_roi, accurate)

        return ProbeContext(pixel_hash_fn=pixel_roi_hash, ocr_fn=_ocr_fn, title_fn=_title_fn)

    async def _do_bg_plan(self, params: dict[str, Any]) -> dict[str, Any]:
        """Track 2: Execute up to 10-step branching micro-plan with local probes & human-yield guard."""
        steps = params.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError("bg_plan requires non-empty 'steps'")
        dry_run = _as_bool(params.get("dry_run"), False)
        target, preflighted = await self._resolve_mutating_target(params)
        probes = await self._make_plan_probes(target)
        watchdog = HumanYieldWatchdog(yield_window_s=float(params.get("yield_window_s", 0.5)))
        runner = BranchingPlanRunner(
            action_runner=lambda st: self._dispatch_plan_step(st, target),
            watchdog=watchdog,
            probes=probes,
            max_steps=int(params.get("max_steps", DEFAULT_MAX_STEPS)),
        )
        res = await runner.run(
            steps=steps,
            human_yield=_as_bool(params.get("human_yield"), True),
            dry_run=dry_run,
        )
        if not dry_run:
            if res.get("status") == "HUMAN_YIELD":
                await self._emit(
                    ReflexEventType.HUMAN_YIELD_TRIGGERED,
                    "bg_plan",
                    {"paused_at": res.get("paused_at"), "executed": res.get("executed", 0)},
                )
            else:
                await self._emit(
                    ReflexEventType.REFLEX_STEP_EXECUTED,
                    "bg_plan",
                    {"status": res.get("status"), "executed": res.get("executed", 0), "ms": res.get("ms", 0)},
                )
        res["pid"] = target.get("pid")
        res["wid"] = target.get("window_id")
        if preflighted:
            res["preflight"] = True
        save_as = str(params.get("save_skill", "")).strip()
        if save_as and res.get("ok") and not dry_run:
            res["compiled_skill"] = self._skills.save_skill(
                name=save_as,
                steps=steps,
                app=str(params.get("app", "")),
                description=str(params.get("description", "")),
                max_steps=int(params.get("max_steps", DEFAULT_MAX_STEPS)),
            )
        return res

    async def _do_skill_save(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._skills.save_skill(
            name=str(params.get("name", "")),
            steps=params.get("steps") or [],
            app=str(params.get("app", "")),
            description=str(params.get("description", "")),
            max_steps=int(params.get("max_steps", DEFAULT_MAX_STEPS)),
            overwrite=_as_bool(params.get("overwrite"), True),
        )

    async def _do_skill_list(self, _params: dict[str, Any]) -> dict[str, Any]:
        items = self._skills.list_skills()
        return {"count": len(items), "skills": items}

    async def _do_skill_delete(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._skills.delete_skill(str(params.get("name", "")))

    async def _do_skill_run(self, params: dict[str, Any]) -> dict[str, Any]:
        """Track 1: Zero-LLM replay of a compiled skill with automatic LLM fallback on drift."""
        name = str(params.get("name", "")).strip()
        if not name:
            raise ValueError("skill_run requires 'name'")
        rec = self._skills.load_skill(name)
        target_params = dict(params)
        if not any(k in target_params for k in ("state_id", "target", "pid", "app", "title")) and rec.get("app"):
            target_params["app"] = rec["app"]
        target, preflighted = await self._resolve_mutating_target(target_params)
        probes = await self._make_plan_probes(target)
        watchdog = HumanYieldWatchdog(yield_window_s=float(params.get("yield_window_s", 0.5)))
        res = await self._skills.run_skill(
            name=name,
            action_runner=lambda st: self._dispatch_plan_step(st, target),
            variables=params.get("vars") if isinstance(params.get("vars"), dict) else {},
            watchdog=watchdog,
            probes=probes,
            human_yield=_as_bool(params.get("human_yield"), True),
            dry_run=_as_bool(params.get("dry_run"), False),
        )
        if not _as_bool(params.get("dry_run"), False):
            ev_type = ReflexEventType.SKILL_REPLAYED if res.get("ok") else ReflexEventType.SKILL_FALLBACK
            await self._emit(
                ev_type,
                "skill_run",
                {"skill": name, "status": res.get("status"), "ms": res.get("ms", 0)},
            )
        res["pid"] = target.get("pid")
        res["wid"] = target.get("window_id")
        if preflighted:
            res["preflight"] = True
        return res

    async def _do_cdp_tabs(self, params: dict[str, Any]) -> dict[str, Any]:
        tabs = await asyncio.to_thread(list_cdp_tabs, int(params.get("port", 9222)))
        return {"count": len(tabs), "tabs": tabs}

    async def _do_cdp_batch(self, params: dict[str, Any]) -> dict[str, Any]:
        res = await asyncio.to_thread(
            run_cdp_batch,
            params.get("steps") or [],
            params.get("ws_url"),
            int(params.get("port", 9222)),
            str(params.get("url_contains", "")),
            str(params.get("title_contains", "")),
            float(params.get("timeout", 10.0)),
        )
        await self._emit(
            ReflexEventType.CDP_BATCH_EXECUTED,
            "cdp_batch",
            {"ok": res.get("ok"), "count": res.get("count", 0), "ms": res.get("ms", 0), "via": res.get("via")},
        )
        return res

    async def _do_bg_ocr(self, params: dict[str, Any]) -> dict[str, Any]:
        srect = params.get("screen_rect")
        roi = params.get("roi")
        image_path = params.get("image_path")
        if not image_path and not srect:
            # Capture via CuaDriver (which owns Screen Recording TCC permission)
            see_params = dict(params)
            see_params["screenshot"] = True
            see_params["tree"] = False
            see_res = await self._do_bg_see(see_params)
            image_path = see_res.get("screen")
        elif not image_path and srect:
            # Try CuaDriver desktop screenshot first so TCC Screen Recording always succeeds
            see_res = await self._do_bg_see({"screenshot": True, "tree": False})
            image_path = see_res.get("screen")
            if image_path and not roi:
                roi = srect
                srect = None
        return await asyncio.to_thread(
            run_ane_ocr,
            image_path,
            tuple(srect) if srect else None,
            tuple(roi) if roi else None,
            _as_bool(params.get("accurate"), True),
        )

    async def _do_bg_cursor(self, params: dict[str, Any]) -> dict[str, Any]:
        binary = find_cua_binary()
        if not binary:
            raise RuntimeError("cua-driver binary not found")
        return await asyncio.to_thread(
            apply_mono_cursor,
            binary,
            self._session,
            self._outbox_dir.parent / "cursor_theme",
            float(params.get("cpu_threshold", 45.0)),
        )


def _extract_list(raw: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    return []
