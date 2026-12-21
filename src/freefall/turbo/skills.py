"""Pre-built One-Shot Hyper-Speed Skills (OCP / SRP) + Native Window Focusing + Procedural Drawing."""

from __future__ import annotations

import asyncio
import json
import math
import time
from pathlib import Path
from typing import Any

from .executors import FreefallVisionExecutor, NativeMacExecutor, _run_proc
from .grid import cell_to_px
from .models import CommandRequest, CommandResult

DEFAULT_UI_CACHE: dict[str, Any] = {
    "screen": {"w": 1280, "h": 720},
    "muse": {"input_rx": 0.65, "input_ry_from_bottom": 36, "send_rx_from_right": 26},
}


def _cat_strokes() -> list[list[tuple[float, float]]]:
    """Cute minimalist cat on a 0..100 normalized canvas."""
    strokes: list[list[tuple[float, float]]] = []
    head = []
    for deg in range(0, 361, 20):
        rad = math.radians(deg)
        head.append((50 + 24 * math.cos(rad), 52 + 22 * math.sin(rad)))
    strokes.append(head)
    strokes.append([(31, 38), (26, 16), (44, 31)])
    strokes.append([(69, 38), (74, 16), (56, 31)])
    strokes.append([(40, 48), (42, 46), (44, 48)])
    strokes.append([(56, 48), (58, 46), (60, 48)])
    strokes.append([(48, 54), (52, 54), (50, 57), (48, 54)])
    strokes.append([(44, 60), (47, 63), (50, 59), (53, 63), (56, 60)])
    strokes.append([(34, 54), (16, 51)])
    strokes.append([(34, 58), (15, 59)])
    strokes.append([(35, 62), (18, 66)])
    strokes.append([(66, 54), (84, 51)])
    strokes.append([(66, 58), (85, 59)])
    strokes.append([(65, 62), (82, 66)])
    return strokes


def _heart_strokes() -> list[list[tuple[float, float]]]:
    pts = []
    for i in range(0, 37):
        t = (i / 36.0) * 2 * math.pi
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((50 + x * 2.0, 48 + y * 2.0))
    return [pts]


def _star_strokes() -> list[list[tuple[float, float]]]:
    pts = []
    for i in range(11):
        r = 32 if i % 2 == 0 else 13
        ang = math.radians(-90 + i * 36)
        pts.append((50 + r * math.cos(ang), 50 + r * math.sin(ang)))
    return [pts]


SHAPE_PRESETS = {
    "cat": _cat_strokes,
    "heart": _heart_strokes,
    "star": _star_strokes,
}


class SkillExecutor:
    """Tier 0: Pre-built 1-round-trip CLI-style skills (Window-aware, keyboard-first, <1s)."""

    tier_name = "tier0_skill"
    ACTIONS = frozenset({
        "list_windows",
        "focus_app",
        "hotkey",
        "grid_click",
        "grid_drag",
        "muse_say",
        "ui_cache_get",
        "ui_cache_set",
        "draw_shape",
        "draw_strokes",
        "open_draw_pad",
    })

    def __init__(
        self,
        base_dir: Path,
        native: NativeMacExecutor,
        vision: FreefallVisionExecutor,
        draw_pad_path: Path,
    ) -> None:
        self._base_dir = base_dir
        self._cache_path = base_dir / "ui_cache.json"
        self._native = native
        self._vision = vision
        self._draw_pad_path = draw_pad_path
        self._ff_win = draw_pad_path.parent / "app" / "build" / "ff-win"

    def can_handle(self, action: str) -> bool:
        return action in self.ACTIONS

    def _load_cache(self) -> dict[str, Any]:
        if self._cache_path.exists():
            try:
                data = json.loads(self._cache_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {**DEFAULT_UI_CACHE, **data}
            except Exception:
                pass
        return dict(DEFAULT_UI_CACHE)

    def _save_cache(self, data: dict[str, Any]) -> None:
        self._base_dir.mkdir(parents=True, exist_ok=True)
        self._cache_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    async def _run_ff_win(self, *args: str) -> dict[str, Any]:
        if not self._ff_win.exists():
            raise RuntimeError(f"ff-win binary missing at {self._ff_win}")
        rc, out, err = await _run_proc(str(self._ff_win), *args, timeout=5.0)
        if rc != 0:
            raise RuntimeError(err or out or "ff-win failed")
        return json.loads(out)

    async def execute(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        try:
            handler = getattr(self, f"_skill_{req.action}")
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

    async def _skill_list_windows(self, _params: dict[str, Any]) -> dict[str, Any]:
        return await self._run_ff_win("list")

    async def _skill_focus_app(self, params: dict[str, Any]) -> dict[str, Any]:
        app = str(params.get("app", "")).strip()
        if not app:
            raise ValueError("Missing 'app'")
        try:
            info = await self._run_ff_win("focus", app)
            if info.get("ok"):
                return info
        except Exception:
            pass
        # If app isn't running yet, launch it via macOS `open -a` then query its window
        await self._native.execute(CommandRequest(action="activate_app", params={"app": app}))
        await asyncio.sleep(0.4)
        return await self._run_ff_win("focus", app)

    async def _skill_hotkey(self, params: dict[str, Any]) -> dict[str, Any]:
        """Zero-mouse keyboard shortcut via Freefall Drive mode (optionally focusing an app first)."""
        keys = str(params.get("keys", "")).strip()
        if not keys:
            raise ValueError("Missing 'keys' (e.g. 'cmd+l', 'cmd+1', 'k', 'space')")
        app = str(params.get("app", "")).strip()
        if app:
            await self._skill_focus_app({"app": app})
        res = await self._vision.execute(CommandRequest(action="ff_act", params={"lines": [f"press {keys}"]}))
        if not res.ok:
            raise RuntimeError(res.error or "hotkey failed")
        return {"app": app or "frontmost", "keys": keys, "results": res.data.get("results", [])}

    async def _skill_ui_cache_get(self, _params: dict[str, Any]) -> dict[str, Any]:
        return self._load_cache()

    async def _skill_ui_cache_set(self, params: dict[str, Any]) -> dict[str, Any]:
        cache = self._load_cache()
        cache.update(params)
        self._save_cache(cache)
        return cache

    async def _skill_grid_click(self, params: dict[str, Any]) -> dict[str, Any]:
        cell = str(params.get("cell", ""))
        cache = self._load_cache()
        sw = int(cache.get("screen", {}).get("w", 1280))
        sh = int(cache.get("screen", {}).get("h", 720))
        x, y = cell_to_px(cell, sw, sh)
        double = bool(params.get("double", False))
        cmd = f"double {x} {y}" if double else f"click {x} {y}"
        res = await self._vision.execute(CommandRequest(action="ff_act", params={"lines": [cmd]}))
        if not res.ok:
            raise RuntimeError(res.error or "grid_click failed")
        return {"cell": cell.upper(), "x": x, "y": y, "results": res.data.get("results", [])}

    async def _skill_grid_drag(self, params: dict[str, Any]) -> dict[str, Any]:
        start_cell = str(params.get("from", ""))
        end_cell = str(params.get("to", ""))
        cache = self._load_cache()
        sw = int(cache.get("screen", {}).get("w", 1280))
        sh = int(cache.get("screen", {}).get("h", 720))
        x1, y1 = cell_to_px(start_cell, sw, sh)
        x2, y2 = cell_to_px(end_cell, sw, sh)
        res = await self._vision.execute(CommandRequest(action="ff_act", params={"lines": [f"drag {x1} {y1} {x2} {y2}"]}))
        if not res.ok:
            raise RuntimeError(res.error or "grid_drag failed")
        return {"from": [x1, y1], "to": [x2, y2], "results": res.data.get("results", [])}

    async def _skill_muse_say(self, params: dict[str, Any]) -> dict[str, Any]:
        """Window-aware one-shot skill: activates Muse natively, reads live bounds, types & sends!"""
        text = str(params.get("text", "")).strip()
        if not text:
            raise ValueError("Missing 'text'")

        focus = await self._skill_focus_app({"app": "Muse"})
        win = focus.get("window")
        if not win:
            raise RuntimeError("Muse window not found on screen")

        # Scale macOS window points to Freefall's 1280x720 frame coordinates
        sw = max(1, int(focus.get("screen_w", 1280)))
        sh = max(1, int(focus.get("screen_h", 720)))
        sx = 1280.0 / sw
        sy = 720.0 / sh

        wx, wy, ww, wh = win["x"], win["y"], win["w"], win["h"]
        # Input bar sits centered horizontally in the chat pane (62% of window width) and ~40pt above bottom
        ix = int(round((wx + ww * 0.55) * sx))
        iy = int(round((wy + wh - 45) * sy))
        send_x = int(round((wx + ww * 0.827) * sx))
        send_y = iy

        await _run_proc("pbcopy", stdin_bytes=text.encode("utf-8"))
        lines = [
            f"click {ix} {iy}",
            "wait 180",
            "press cmd+v",
            "wait 180",
            f"click {send_x} {send_y}",
        ]
        res = await self._vision.execute(CommandRequest(action="ff_act", params={"lines": lines}))
        if not res.ok:
            raise RuntimeError(res.error or "muse_say failed")
        return {
            "app": focus.get("app"),
            "window": win,
            "input_px": [ix, iy],
            "send_px": [send_x, send_y],
            "sent": text,
            "results": res.data.get("results", []),
        }

    async def _skill_open_draw_pad(self, _params: dict[str, Any]) -> dict[str, Any]:
        url = f"file://{self._draw_pad_path}"
        res = await self._native.execute(CommandRequest(action="chrome_open_url", params={"url": url}))
        if not res.ok:
            raise RuntimeError(res.error or "open_draw_pad failed")
        await asyncio.sleep(0.45)
        return {"opened": url}

    async def _skill_draw_strokes(self, params: dict[str, Any]) -> dict[str, Any]:
        """Draw normalized 0..100 strokes inside the front Chrome/app window dynamically."""
        strokes = params.get("strokes")
        if not isinstance(strokes, list) or not strokes:
            raise ValueError("'strokes' must be a non-empty list of polylines")
        open_pad = bool(params.get("open_pad", False))
        if open_pad:
            await self._skill_open_draw_pad({})

        box = params.get("box")
        if not box:
            # Auto-fit inside Google Chrome's live window bounds!
            try:
                focus = await self._skill_focus_app({"app": "Google Chrome"})
                win = focus.get("window")
                if win:
                    sx = 1280.0 / max(1, int(focus.get("screen_w", 1280)))
                    sy = 720.0 / max(1, int(focus.get("screen_h", 720)))
                    pad_x = int(win["w"] * 0.15)
                    pad_top = 120
                    pad_bot = 40
                    box = {
                        "x": int(round((win["x"] + pad_x) * sx)),
                        "y": int(round((win["y"] + pad_top) * sy)),
                        "w": max(160, int(round((win["w"] - pad_x * 2) * sx))),
                        "h": max(160, int(round((win["h"] - pad_top - pad_bot) * sy))),
                    }
            except Exception:
                pass
        if not box:
            box = {"x": 140, "y": 230, "w": 380, "h": 300}

        bx, by, bw, bh = int(box["x"]), int(box["y"]), int(box["w"]), int(box["h"])
        lines: list[str] = []
        for poly in strokes:
            if not isinstance(poly, list) or len(poly) < 2:
                continue
            pts = [
                (int(round(bx + (float(p[0]) / 100.0) * bw)), int(round(by + (float(p[1]) / 100.0) * bh)))
                for p in poly
            ]
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                lines.append(f"drag {x1} {y1} {x2} {y2}")

        if not lines:
            raise ValueError("No valid stroke segments generated")

        res = await self._vision.execute(CommandRequest(action="ff_act", params={"lines": lines}))
        if not res.ok:
            raise RuntimeError(res.error or "draw_strokes failed")
        return {"segments": len(lines), "box": box}

    async def _skill_draw_shape(self, params: dict[str, Any]) -> dict[str, Any]:
        shape = str(params.get("shape", "cat")).lower().strip()
        factory = SHAPE_PRESETS.get(shape)
        if factory is None:
            raise ValueError(f"Unknown shape '{shape}'. Available: {', '.join(sorted(SHAPE_PRESETS))}")
        return await self._skill_draw_strokes({
            "strokes": factory(),
            "box": params.get("box"),
            "open_pad": bool(params.get("open_pad", True)),
        })
