"""3-Tier SOLID Action Executors: Tier 1 Native macOS, Tier 2 AX Tree, Tier 3 Freefall Vision."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any, Protocol

from .models import CommandRequest, CommandResult


class ActionExecutor(Protocol):
    """Strategy interface for tier executors (ISP / DIP / OCP)."""

    tier_name: str

    def can_handle(self, action: str) -> bool: ...
    async def execute(self, req: CommandRequest) -> CommandResult: ...


async def _run_proc(
    *args: str,
    stdin_bytes: bytes | None = None,
    timeout: float = 12.0,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return -1, "", "timeout"
    return proc.returncode or 0, out.decode("utf-8", errors="replace").strip(), err.decode("utf-8", errors="replace").strip()


def _as_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


class NativeMacExecutor:
    """Tier 1: Zero-vision-token native macOS automation (AppleScript, Chrome, Clipboard, Media)."""

    tier_name = "tier1_native"
    ACTIONS = frozenset({
        "activate_app",
        "list_apps",
        "open_url",
        "chrome_list_tabs",
        "chrome_pause_all",
        "chrome_open_url",
        "chrome_close_tab",
        "paste_text",
        "press_key",
        "volume",
    })

    def can_handle(self, action: str) -> bool:
        return action in self.ACTIONS

    async def execute(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        try:
            handler = getattr(self, f"_do_{req.action}")
            data = await handler(req.params)
            return CommandResult(
                id=req.id,
                ok=True,
                tier=self.tier_name,
                data=data,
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

    async def _do_activate_app(self, params: dict[str, Any]) -> dict[str, Any]:
        app = str(params.get("app", "")).strip()
        if not app:
            raise ValueError("Missing 'app'")
        rc, _, err = await _run_proc("open", "-a", app)
        if rc != 0:
            # Fallback to AppleScript activate by process/app name
            script = f'tell application "{_as_escape(app)}" to activate'
            rc2, _, err2 = await _run_proc("osascript", "-e", script)
            if rc2 != 0:
                raise RuntimeError(f"Failed to activate '{app}': {err or err2}")
        else:
            await _run_proc("osascript", "-e", f'tell application "{_as_escape(app)}" to activate')
        return {"activated": app}

    async def _do_list_apps(self, _params: dict[str, Any]) -> dict[str, Any]:
        jxa = """
        const se = Application("System Events");
        const procs = se.applicationProcesses.whose({backgroundOnly: false})();
        const front = procs.find(p => p.frontmost());
        JSON.stringify({
            frontmost: front ? front.name() : null,
            apps: procs.map(p => p.name())
        });
        """
        rc, out, err = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa)
        if rc != 0:
            raise RuntimeError(err or "list_apps failed")
        return json.loads(out)

    async def _do_open_url(self, params: dict[str, Any]) -> dict[str, Any]:
        url = str(params.get("url", "")).strip()
        if not url:
            raise ValueError("Missing 'url'")
        app = params.get("app")
        args = ["open", "-a", str(app), url] if app else ["open", url]
        rc, _, err = await _run_proc(*args)
        if rc != 0:
            raise RuntimeError(err or "open_url failed")
        return {"opened": url, "app": app or "default"}

    async def _do_chrome_list_tabs(self, _params: dict[str, Any]) -> dict[str, Any]:
        jxa = """
        const chrome = Application("Google Chrome");
        const out = [];
        chrome.windows().forEach((w, wi) => {
            const activeIdx = w.activeTabIndex();
            w.tabs().forEach((t, ti) => {
                out.push({w: wi + 1, t: ti + 1, active: (ti + 1) === activeIdx, title: t.title(), url: t.url()});
            });
        });
        JSON.stringify({tabs: out});
        """
        rc, out, err = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa)
        if rc != 0:
            raise RuntimeError(err or "chrome_list_tabs failed")
        return json.loads(out)

    async def _do_chrome_pause_all(self, _params: dict[str, Any]) -> dict[str, Any]:
        # First try instant JS pause across every Chrome tab (works on background tabs, 0 focus steal!)
        jxa_js = """
        const chrome = Application("Google Chrome");
        let paused = 0;
        let jsBlocked = false;
        const ytTabs = [];
        chrome.windows().forEach((w, wi) => {
            w.tabs().forEach((t, ti) => {
                const url = t.url() || "";
                if (/youtube\\.com|youtu\\.be|bilibili\\.com|vimeo\\.com|twitch\\.tv/i.test(url)) {
                    ytTabs.push({w: wi + 1, t: ti + 1, title: t.title()});
                }
                if (!jsBlocked) {
                    try {
                        t.execute({javascript: "document.querySelectorAll('video,audio').forEach(e=>{if(!e.paused)e.pause()});"});
                        paused++;
                    } catch (e) {
                        jsBlocked = true;
                    }
                }
            });
        });
        JSON.stringify({method: jsBlocked ? "fallback_needed" : "chrome_js", checked: paused, media_tabs: ytTabs});
        """
        rc, out, err = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa_js)
        if rc != 0:
            raise RuntimeError(err or "chrome_pause_all failed")
        info = json.loads(out)
        if info["method"] == "chrome_js":
            return info

        # Fallback if Chrome's "Allow JavaScript from Apple Events" is disabled:
        # Activate Chrome, visit each media tab, and press 'k' (YouTube pause) / space only when needed,
        # or click the AX Pause button if present.
        media_tabs = info.get("media_tabs", [])
        if not media_tabs:
            return {"method": "none", "message": "No media tabs found in Chrome"}

        fallback_script = """
        tell application "Google Chrome" to activate
        delay 0.25
        set pausedList to {}
        tell application "Google Chrome"
            repeat with w in windows
                set tabCount to count of tabs of w
                repeat with ti from 1 to tabCount
                    set u to URL of tab ti of w
                    if u contains "youtube.com/watch" or u contains "youtu.be" then
                        set active tab index of w to ti
                        delay 0.25
                        tell application "System Events"
                            keystroke "k"
                        end tell
                        set end of pausedList to (title of tab ti of w)
                        delay 0.15
                    end if
                end repeat
            end repeat
        end tell
        return pausedList as text
        """
        rc2, out2, err2 = await _run_proc("osascript", "-e", fallback_script)
        if rc2 != 0:
            raise RuntimeError(err2 or "chrome fallback pause failed")
        return {
            "method": "youtube_hotkey_fallback",
            "tabs_toggled": len(media_tabs),
            "note": "Enable Chrome View > Developer > Allow JavaScript from Apple Events for silent background pause.",
            "detail": out2,
        }

    async def _do_chrome_open_url(self, params: dict[str, Any]) -> dict[str, Any]:
        url = str(params.get("url", "")).strip()
        if not url:
            raise ValueError("Missing 'url'")
        pause_others = bool(params.get("pause_others", False))
        pause_info = None
        if pause_others:
            try:
                pause_info = await self._do_chrome_pause_all({})
            except Exception as exc:
                pause_info = {"error": str(exc)}
        script = f"""
        tell application "Google Chrome"
            activate
            if (count of windows) = 0 then
                make new window
            end if
            tell front window
                make new tab with properties {{URL:"{_as_escape(url)}"}}
            end tell
        end tell
        """
        rc, _, err = await _run_proc("osascript", "-e", script)
        if rc != 0:
            raise RuntimeError(err or "chrome_open_url failed")
        res: dict[str, Any] = {"opened": url}
        if pause_info is not None:
            res["paused_others"] = pause_info
        return res

    async def _do_chrome_close_tab(self, params: dict[str, Any]) -> dict[str, Any]:
        match = str(params.get("match", "")).lower().strip()
        if not match:
            raise ValueError("Missing 'match' substring for title/url")
        jxa = f"""
        const chrome = Application("Google Chrome");
        const needle = {json.dumps(match)};
        let closed = 0;
        chrome.windows().forEach(w => {{
            const tabs = w.tabs();
            for (let i = tabs.length - 1; i >= 0; i--) {{
                const t = tabs[i];
                const hay = ((t.title() || "") + " " + (t.url() || "")).toLowerCase();
                if (hay.includes(needle)) {{
                    t.close();
                    closed++;
                }}
            }}
        }});
        JSON.stringify({{closed}});
        """
        rc, out, err = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa)
        if rc != 0:
            raise RuntimeError(err or "chrome_close_tab failed")
        return json.loads(out)

    async def _do_paste_text(self, params: dict[str, Any]) -> dict[str, Any]:
        text = str(params.get("text", ""))
        if not text:
            raise ValueError("Missing 'text'")
        app = params.get("app")
        submit = bool(params.get("submit", False))
        if app:
            await self._do_activate_app({"app": str(app)})
            await asyncio.sleep(0.25)
        rc, _, err = await _run_proc("pbcopy", stdin_bytes=text.encode("utf-8"))
        if rc != 0:
            raise RuntimeError(f"pbcopy failed: {err}")
        enter_part = "\n            delay 0.15\n            key code 36" if submit else ""
        script = f"""
        tell application "System Events"
            keystroke "v" using command down{enter_part}
        end tell
        """
        rc2, _, err2 = await _run_proc("osascript", "-e", script)
        if rc2 != 0:
            raise RuntimeError(f"paste failed: {err2}")
        return {"pasted_chars": len(text), "submitted": submit, "app": app or "frontmost"}

    async def _do_press_key(self, params: dict[str, Any]) -> dict[str, Any]:
        key = str(params.get("key", "")).strip().lower()
        mods = [str(m).lower() for m in (params.get("modifiers") or [])]
        if not key:
            raise ValueError("Missing 'key'")
        key_codes = {"return": 36, "enter": 36, "escape": 53, "esc": 53, "tab": 48, "space": 49, "delete": 51}
        mod_map = {"cmd": "command down", "command": "command down", "shift": "shift down", "alt": "option down", "option": "option down", "ctrl": "control down", "control": "control down"}
        using = ""
        mapped = [mod_map[m] for m in mods if m in mod_map]
        if mapped:
            using = f" using {{{', '.join(mapped)}}}"
        if key in key_codes:
            cmd = f"key code {key_codes[key]}{using}"
        else:
            cmd = f'keystroke "{_as_escape(key)}"{using}'
        rc, _, err = await _run_proc("osascript", "-e", f'tell application "System Events" to {cmd}')
        if rc != 0:
            raise RuntimeError(err or "press_key failed")
        return {"pressed": key, "modifiers": mods}

    async def _do_volume(self, params: dict[str, Any]) -> dict[str, Any]:
        if "muted" in params:
            muted = "true" if params["muted"] else "false"
            await _run_proc("osascript", "-e", f"set volume output muted {muted}")
            return {"muted": bool(params["muted"])}
        if "level" in params:
            lvl = max(0, min(100, int(params["level"])))
            await _run_proc("osascript", "-e", f"set volume output volume {lvl}")
            return {"level": lvl}
        rc, out, _ = await _run_proc("osascript", "-e", "output volume of (get volume settings)")
        return {"level": int(out) if rc == 0 and out.isdigit() else None}


class AccessibilityExecutor:
    """Tier 2: Compact Accessibility UI Tree inspection & semantic interaction (~150 tokens)."""

    tier_name = "tier2_ax"
    ACTIONS = frozenset({"ax_snapshot", "ax_focus_and_paste"})

    def can_handle(self, action: str) -> bool:
        return action in self.ACTIONS

    async def execute(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        try:
            if req.action == "ax_snapshot":
                data = await self._ax_snapshot(req.params)
            else:
                data = await self._ax_focus_and_paste(req.params)
            return CommandResult(
                id=req.id,
                ok=True,
                tier=self.tier_name,
                data=data,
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

    async def _ax_snapshot(self, params: dict[str, Any]) -> dict[str, Any]:
        app = str(params.get("app", "")).strip()
        max_items = int(params.get("max_items", 40))
        jxa = f"""
        const se = Application("System Events");
        let proc = null;
        const target = {json.dumps(app)};
        if (target) {{
            const matches = se.applicationProcesses.whose({{name: target}})();
            if (matches.length > 0) proc = matches[0];
        }}
        if (!proc) {{
            const front = se.applicationProcesses.whose({{frontmost: true}})();
            if (front.length > 0) proc = front[0];
        }}
        if (!proc) throw new Error("No target process found");
        const appName = proc.name();
        const wins = proc.windows();
        const winTitle = wins.length > 0 ? (wins[0].name() || "") : "";
        const wanted = new Set(["AXButton", "AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXCheckBox", "AXPopUpButton", "AXLink", "AXTab"]);
        const items = [];
        const limit = {max_items};
        if (wins.length > 0) {{
            const all = wins[0].entireContents();
            for (let i = 0; i < all.length && items.length < limit; i++) {{
                try {{
                    const el = all[i];
                    const role = el.role();
                    if (!wanted.has(role)) continue;
                    const pos = el.position();
                    const sz = el.size();
                    if (!pos || !sz || sz[0] <= 0 || sz[1] <= 0) continue;
                    let title = "";
                    try {{ title = el.title() || el.description() || el.help() || ""; }} catch (e) {{}}
                    let val = "";
                    if (role === "AXTextField" || role === "AXTextArea" || role === "AXSearchField") {{
                        try {{ val = String(el.value() || "").slice(0, 60); }} catch (e) {{}}
                    }}
                    items.push({{
                        i: items.length + 1,
                        role: role.replace("AX", ""),
                        title: String(title).slice(0, 60),
                        cx: Math.round(pos[0] + sz[0] / 2),
                        cy: Math.round(pos[1] + sz[1] / 2),
                        w: Math.round(sz[0]),
                        h: Math.round(sz[1]),
                        ...(val ? {{val}} : {{}})
                    }});
                }} catch (e) {{}}
            }}
        }}
        JSON.stringify({{app: appName, window: winTitle, elements: items}});
        """
        rc, out, err = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa, timeout=10.0)
        if rc != 0:
            raise RuntimeError(err or "ax_snapshot failed")
        return json.loads(out)

    async def _ax_focus_and_paste(self, params: dict[str, Any]) -> dict[str, Any]:
        app = str(params.get("app", "")).strip()
        text = str(params.get("text", ""))
        submit = bool(params.get("submit", True))
        if not text:
            raise ValueError("Missing 'text'")
        if app:
            await _run_proc("open", "-a", app)
            await _run_proc("osascript", "-e", f'tell application "{_as_escape(app)}" to activate')
            await asyncio.sleep(0.35)

        await _run_proc("pbcopy", stdin_bytes=text.encode("utf-8"))

        jxa = f"""
        const se = Application("System Events");
        let proc = null;
        const target = {json.dumps(app)};
        if (target) {{
            const matches = se.applicationProcesses.whose({{name: target}})();
            if (matches.length > 0) proc = matches[0];
        }}
        if (!proc) {{
            const front = se.applicationProcesses.whose({{frontmost: true}})();
            if (front.length > 0) proc = front[0];
        }}
        if (!proc) throw new Error("No target process found");
        const wins = proc.windows();
        let best = null;
        let bestScore = -1;
        let bestInfo = null;
        if (wins.length > 0) {{
            const all = wins[0].entireContents();
            for (let i = 0; i < all.length; i++) {{
                try {{
                    const el = all[i];
                    const role = el.role();
                    if (role !== "AXTextArea" && role !== "AXTextField" && role !== "AXSearchField" && role !== "AXComboBox") continue;
                    const pos = el.position();
                    const sz = el.size();
                    if (!pos || !sz || sz[0] <= 20 || sz[1] <= 10) continue;
                    const cy = Math.round(pos[1] + sz[1] / 2);
                    const score = (sz[0] >= 120 ? 10000 : 0) + cy;
                    if (score > bestScore) {{
                        bestScore = score;
                        best = el;
                        bestInfo = {{role: role.replace("AX", ""), cx: Math.round(pos[0] + sz[0] / 2), cy, w: Math.round(sz[0]), h: Math.round(sz[1])}};
                    }}
                }} catch (e) {{}}
            }}
        }}
        let axFocused = false;
        if (best) {{
            try {{ best.focused = true; axFocused = true; }} catch (e) {{}}
        }}
        JSON.stringify({{app: proc.name(), ax_focused: axFocused, target_input: bestInfo}});
        """
        rc, out, _ = await _run_proc("osascript", "-l", "JavaScript", "-e", jxa, timeout=10.0)
        info = json.loads(out) if rc == 0 and out else {"app": app or "frontmost", "ax_focused": False, "target_input": None}

        enter_part = "\n            delay 0.15\n            key code 36" if submit else ""
        paste_script = f"""
        tell application "System Events"
            keystroke "v" using command down{enter_part}
        end tell
        """
        rc2, _, err2 = await _run_proc("osascript", "-e", paste_script)
        if rc2 != 0:
            raise RuntimeError(f"paste failed: {err2}")
        info["pasted_chars"] = len(text)
        info["submitted"] = submit
        return info


class FreefallVisionExecutor:
    """Tier 3: Direct Freefall control-socket bridge (HID drive clicks, observe JPEG, mode)."""

    tier_name = "tier3_vision"
    ACTIONS = frozenset({"ff_act", "ff_observe", "ff_set_mode"})

    def __init__(
        self,
        socket_path: str | None = None,
        outbox_dir: Path | None = None,
    ) -> None:
        self._socket_path = socket_path or str(Path.home() / ".freefall" / "control-8765.sock")
        self._outbox_dir = outbox_dir or Path.home() / ".freefall" / "outbox"

    def can_handle(self, action: str) -> bool:
        return action in self.ACTIONS

    async def _call_socket(self, op: str, **args: Any) -> dict[str, Any]:
        reader, writer = await asyncio.open_unix_connection(self._socket_path, limit=16 << 20)
        try:
            writer.write(json.dumps({"op": op, **args}).encode("utf-8") + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=25.0)
            return json.loads(line.decode("utf-8"))
        finally:
            writer.close()

    async def execute(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        try:
            if req.action == "ff_act":
                lines = req.params.get("lines")
                if not isinstance(lines, list) or not lines:
                    raise ValueError("'lines' must be a non-empty list of Freefall commands")
                res = await self._call_socket("act", lines=[str(x) for x in lines])
                if "error" in res:
                    raise RuntimeError(str(res["error"]))
                data = {"results": res.get("value", [])}
            elif req.action == "ff_set_mode":
                mode = str(req.params.get("mode", "")).strip()
                res = await self._call_socket("set_mode", mode=mode)
                if "error" in res:
                    raise RuntimeError(str(res["error"]))
                data = {"mode": res.get("value", mode)}
            else:
                res = await self._call_socket("observe")
                if "error" in res:
                    raise RuntimeError(str(res["error"]))
                val = res.get("value", {})
                meta = {k: v for k, v in val.items() if k != "jpeg"}
                if "jpeg" in val:
                    self._outbox_dir.mkdir(parents=True, exist_ok=True)
                    raw = base64.b64decode(val["jpeg"])
                    if bool(req.params.get("grid", True)):
                        from .grid import render_grid_overlay
                        raw, ow, oh = render_grid_overlay(
                            raw,
                            out_width=int(req.params.get("max_width", 960)),
                            quality=int(req.params.get("quality", 68)),
                        )
                        meta["grid"] = "A1..P9"
                        meta["screen"] = [ow, oh]
                    img_path = self._outbox_dir / "latest_screen.jpg"
                    img_path.write_bytes(raw)
                    meta["screen_path"] = str(img_path)
                    meta["bytes"] = len(raw)
                data = meta
            return CommandResult(
                id=req.id,
                ok=True,
                tier=self.tier_name,
                data=data,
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
