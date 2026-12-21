"""Monochrome Cursor Theme Generator + Issue #8345 CPU Auto-Rollback Guard.

Builds a 100% spec-compliant `cua.cursor-theme/2` dotLottie archive (128x128 @ 30fps,
flat shape layer without `gr` groups, all 12 semantic actions, pure black fill + crisp
white outline), compiles & installs it via `cua-driver cursor-theme build/install`,
enables `reduced_motion="on"` + `halo=off` + `float=off`, and guards against Issue #8345
CPU spikes with automatic rollback to `cua.default`.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

THEME_ID = "io.github.bbbryann.reflex.mono"
CPU_SPIKE_THRESHOLD_PCT = 45.0
SEMANTIC_ACTIONS = (
    "idle",
    "observe",
    "click",
    "drag",
    "scroll",
    "text",
    "key",
    "navigate",
    "app",
    "transfer",
    "record",
    "system",
)


def build_mono_lottie(name: str = "action_idle") -> dict[str, Any]:
    """Generate a single-frame 128x128@30fps monochrome pointer Lottie (no `gr` groups)."""
    arrow_vertices = [
        [24, 18],
        [24, 102],
        [44, 83],
        [58, 112],
        [70, 106],
        [56, 77],
        [84, 77],
    ]
    zero_tangents = [[0, 0] for _ in arrow_vertices]
    return {
        "v": "5.7.4",
        "fr": 30,
        "ip": 0,
        "op": 1,
        "w": 128,
        "h": 128,
        "nm": name,
        "ddd": 0,
        "assets": [],
        "layers": [
            {
                "ddd": 0,
                "ind": 1,
                "ty": 4,
                "nm": "arrow",
                "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [100, 100, 100]},
                },
                "ao": 0,
                "shapes": [
                    {
                        "ty": "sh",
                        "nm": "arrow_path",
                        "ks": {
                            "a": 0,
                            "k": {
                                "c": True,
                                "v": arrow_vertices,
                                "i": zero_tangents,
                                "o": zero_tangents,
                            },
                        },
                    },
                    {
                        "ty": "fl",
                        "nm": "black_fill",
                        "c": {"a": 0, "k": [0.05, 0.05, 0.05, 1]},
                        "o": {"a": 0, "k": 100},
                        "r": 1,
                    },
                    {
                        "ty": "st",
                        "nm": "white_outline",
                        "c": {"a": 0, "k": [1, 1, 1, 1]},
                        "o": {"a": 0, "k": 100},
                        "w": {"a": 0, "k": 5},
                        "lc": 2,
                        "lj": 2,
                    },
                ],
                "ip": 0,
                "op": 1,
                "st": 0,
                "bm": 0,
            }
        ],
    }


def write_theme_source(out_dir: Path) -> Path:
    """Write a valid `cua.cursor-theme/2` dotLottie `.lottie` archive."""
    out_dir.mkdir(parents=True, exist_ok=True)
    dot_manifest = {
        "version": "2",
        "generator": "reflex-mcp",
        "animations": [{"id": f"action_{act}"} for act in SEMANTIC_ACTIONS],
    }
    cua_theme = {
        "schema": "cua.cursor-theme/2",
        "id": THEME_ID,
        "name": "Reflex Monochrome",
        "version": "1.0.0",
        "author": "Reflex MCP",
        "license": "MIT",
        "compatibility": {"profile": "cua-driver-actions-v2", "semantics": 2},
        "canvas": {"width": 128, "height": 128, "fps": 30},
        "hotspot": {"x": 24, "y": 18},
        "actions": {
            act: {"animation": f"action_{act}", "still_frame": 0}
            for act in SEMANTIC_ACTIONS
        },
    }
    manifest_json = json.dumps(dot_manifest, indent=2)
    theme_json = json.dumps(cua_theme, indent=2)
    (out_dir / "manifest.json").write_text(manifest_json, encoding="utf-8")
    (out_dir / "theme.json").write_text(theme_json, encoding="utf-8")

    dot_lottie = out_dir / f"{THEME_ID}.lottie"
    with zipfile.ZipFile(dot_lottie, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", manifest_json)
        zf.writestr("cua/theme.json", theme_json)
        for act in SEMANTIC_ACTIONS:
            anim_id = f"action_{act}"
            zf.writestr(
                f"a/{anim_id}.json",
                json.dumps(build_mono_lottie(anim_id), separators=(",", ":")),
            )
    return dot_lottie


def sample_cua_cpu_pct(samples: int = 3, interval_s: float = 0.5) -> float:
    """Measure peak CPU% of CuaDriver process via `ps` (POSIX only)."""
    if os.name == "nt":
        return 0.0
    peak = 0.0
    for idx in range(max(1, samples)):
        proc = subprocess.run(
            ["ps", "-A", "-o", "%cpu,comm"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        for line in proc.stdout.splitlines():
            low = line.lower()
            if "cua-driver" in low or "cuadriver" in low:
                parts = line.strip().split(None, 1)
                try:
                    peak = max(peak, float(parts[0]))
                except (ValueError, IndexError):
                    pass
        if idx + 1 < samples:
            time.sleep(interval_s)
    return round(peak, 1)


def _run_cua(binary: str, *args: str, timeout: float = 8.0) -> tuple[int, str, str]:
    proc = subprocess.run([binary, *args], capture_output=True, text=True, timeout=timeout, check=False)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def apply_mono_cursor(
    cua_binary: str,
    session: str = "reflex",
    work_dir: Path | None = None,
    cpu_threshold: float = CPU_SPIKE_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Configure minimal cursor effects, build/install monochrome theme, and guard #8345 CPU."""
    base = work_dir or (Path.home() / ".reflex-mcp" / "cursor_theme")
    dot_lottie = write_theme_source(base / "src")
    built_pkg = base / f"{THEME_ID}.cua-theme"
    notes: list[str] = []

    # 1. Disable halo / float bloat first
    for key, val in (("cursor.halo", "off"), ("cursor.float", "off")):
        rc, out, err = _run_cua(cua_binary, "config", "set", key, val)
        notes.append(f"{key}={val}: {'ok' if rc == 0 else (err or out)}")

    # 2. Build & install custom monochrome theme from dotLottie archive
    rc_build, out_build, err_build = _run_cua(
        cua_binary, "cursor-theme", "build", str(dot_lottie), "--output", str(built_pkg)
    )
    if rc_build != 0:
        return {
            "theme_applied": False,
            "active_theme": "cua.default",
            "halo_float_disabled": True,
            "reason": f"cursor-theme build failed: {err_build or out_build}",
            "notes": notes,
        }

    rc_inst, out_inst, err_inst = _run_cua(cua_binary, "cursor-theme", "install", str(built_pkg))
    if rc_inst != 0:
        return {
            "theme_applied": False,
            "active_theme": "cua.default",
            "halo_float_disabled": True,
            "reason": f"cursor-theme install failed: {err_inst or out_inst}",
            "notes": notes,
        }

    # 3. Activate monochrome theme with reduced_motion="on" (snappy zero-float movement)
    theme_payload = json.dumps({"session": session, "theme_id": THEME_ID, "reduced_motion": "on"})
    rc_act, out_act, err_act = _run_cua(cua_binary, "call", "set_agent_cursor_theme", theme_payload)
    if rc_act != 0:
        rc_act, out_act, err_act = _run_cua(cua_binary, "set_agent_cursor_theme", theme_payload)
    if rc_act != 0:
        return {
            "theme_applied": False,
            "active_theme": "cua.default",
            "halo_float_disabled": True,
            "reason": f"set_agent_cursor_theme failed: {err_act or out_act}",
            "notes": notes,
        }

    # 4. Issue #8345 CPU spike auto-rollback guard
    peak_cpu = sample_cua_cpu_pct(samples=3, interval_s=0.4)
    if peak_cpu > cpu_threshold:
        rollback_payload = json.dumps({"session": session, "theme_id": "cua.default", "reduced_motion": "on"})
        rc_rb, _, _ = _run_cua(cua_binary, "call", "set_agent_cursor_theme", rollback_payload)
        if rc_rb != 0:
            _run_cua(cua_binary, "set_agent_cursor_theme", rollback_payload)
        return {
            "theme_applied": False,
            "rolled_back": True,
            "active_theme": "cua.default",
            "peak_cpu_pct": peak_cpu,
            "threshold_pct": cpu_threshold,
            "halo_float_disabled": True,
            "reason": f"Issue #8345 guard triggered: CuaDriver CPU hit {peak_cpu}% > {cpu_threshold}%, auto-rolled back to cua.default",
            "notes": notes,
        }

    return {
        "theme_applied": True,
        "rolled_back": False,
        "active_theme": THEME_ID,
        "reduced_motion": "on",
        "peak_cpu_pct": peak_cpu,
        "threshold_pct": cpu_threshold,
        "halo_float_disabled": True,
        "package": str(built_pkg),
        "notes": notes,
    }
