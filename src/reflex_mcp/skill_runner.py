"""Track 1: Zero-LLM Compiled Skill Runner (~/.reflex-mcp/skills/<name>.json).

Compiles verified `bg_plan` workflows into reusable local JSON skills with:
- Strict skill name sanitization (`[a-zA-Z0-9_-]{1,64}`) and hard cap (`MAX_SKILLS=64`).
- `{{var}}` parameter substitution across step payloads & expect clauses.
- Zero-LLM replay through `BranchingPlanRunner` (with L0/L1 probes & Human-Yield Watchdog).
- Automatic `fallback_to_llm: true` handoff whenever a screen expectation fails or drifts.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from .reflex_engine import (
    BranchingPlanRunner,
    DEFAULT_MAX_STEPS,
    HumanYieldWatchdog,
    ProbeContext,
    validate_plan,
)

SKILL_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
MAX_SKILLS = 64


def sanitize_skill_name(name: str) -> str:
    cleaned = str(name or "").strip()
    if not SKILL_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid skill name {cleaned!r}: must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{{0,63}}$"
        )
    return cleaned


def _substitute_templates(obj: Any, variables: dict[str, Any]) -> Any:
    if isinstance(obj, str):
        full = TEMPLATE_RE.fullmatch(obj)
        if full and full.group(1) in variables:
            return variables[full.group(1)]

        def _repl(m: re.Match[str]) -> str:
            key = m.group(1)
            return str(variables[key]) if key in variables else m.group(0)

        return TEMPLATE_RE.sub(_repl, obj)
    if isinstance(obj, list):
        return [_substitute_templates(x, variables) for x in obj]
    if isinstance(obj, dict):
        return {k: _substitute_templates(v, variables) for k, v in obj.items()}
    return obj


def _find_unresolved_vars(obj: Any) -> list[str]:
    found: set[str] = set()
    if isinstance(obj, str):
        for m in TEMPLATE_RE.finditer(obj):
            found.add(m.group(1))
    elif isinstance(obj, list):
        for x in obj:
            found.update(_find_unresolved_vars(x))
    elif isinstance(obj, dict):
        for v in obj.values():
            found.update(_find_unresolved_vars(v))
    return sorted(found)


class CompiledSkillStore:
    """Manages compiled Track 1 JSON skills under ~/.reflex-mcp/skills/."""

    def __init__(self, skills_dir: Path | None = None) -> None:
        self.skills_dir = skills_dir or (Path.home() / ".reflex-mcp" / "skills")

    def _path(self, name: str) -> Path:
        return self.skills_dir / f"{sanitize_skill_name(name)}.json"

    def save_skill(
        self,
        name: str,
        steps: list[dict[str, Any]],
        app: str = "",
        description: str = "",
        max_steps: int = DEFAULT_MAX_STEPS,
        overwrite: bool = True,
    ) -> dict[str, Any]:
        safe_name = sanitize_skill_name(name)
        validate_plan(steps)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        path = self._path(safe_name)
        if not path.exists():
            existing = list(self.skills_dir.glob("*.json"))
            if len(existing) >= MAX_SKILLS:
                raise RuntimeError(f"Skill limit reached (MAX_SKILLS={MAX_SKILLS})")
        elif not overwrite:
            raise FileExistsError(f"Skill '{safe_name}' already exists")

        now = int(time.time())
        record = {
            "name": safe_name,
            "version": 1,
            "app": str(app or "").strip(),
            "description": str(description or "").strip()[:200],
            "max_steps": int(max_steps),
            "steps": steps,
            "stats": {"runs": 0, "successes": 0, "last_run_at": None, "avg_ms": 0},
            "updated_at": now,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return {"saved": safe_name, "path": str(path), "steps": len(steps), "app": record["app"]}

    def load_skill(self, name: str) -> dict[str, Any]:
        path = self._path(name)
        if not path.exists():
            raise FileNotFoundError(f"Skill '{name}' not found")
        return json.loads(path.read_text(encoding="utf-8"))

    def list_skills(self) -> list[dict[str, Any]]:
        if not self.skills_dir.exists():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(self.skills_dir.glob("*.json")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
                out.append({
                    "name": rec.get("name", p.stem),
                    "app": rec.get("app", ""),
                    "description": rec.get("description", ""),
                    "steps": len(rec.get("steps", [])),
                    "runs": rec.get("stats", {}).get("runs", 0),
                    "successes": rec.get("stats", {}).get("successes", 0),
                    "avg_ms": rec.get("stats", {}).get("avg_ms", 0),
                })
            except Exception:
                continue
        return out

    def delete_skill(self, name: str) -> dict[str, Any]:
        path = self._path(name)
        if not path.exists():
            return {"deleted": False, "name": sanitize_skill_name(name), "reason": "not_found"}
        path.unlink(missing_ok=True)
        return {"deleted": True, "name": sanitize_skill_name(name)}

    async def run_skill(
        self,
        name: str,
        action_runner: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        variables: dict[str, Any] | None = None,
        watchdog: HumanYieldWatchdog | None = None,
        probes: ProbeContext | None = None,
        human_yield: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        rec = self.load_skill(name)
        steps = _substitute_templates(rec["steps"], variables or {})
        missing = _find_unresolved_vars(steps)
        if missing:
            return {
                "ok": False,
                "status": "MISSING_VARS",
                "missing_vars": missing,
                "error": f"Missing template variable(s): {', '.join(missing)}",
                "skill": rec["name"],
                "track": "track1_compiled",
                "fallback_to_llm": True,
                "executed": 0,
                "trace": [],
                "ms": 0,
            }
        runner = BranchingPlanRunner(
            action_runner=action_runner,
            watchdog=watchdog,
            probes=probes,
            max_steps=int(rec.get("max_steps", DEFAULT_MAX_STEPS)),
        )
        res = await runner.run(steps=steps, human_yield=human_yield, dry_run=dry_run)
        res["skill"] = rec["name"]
        res["track"] = "track1_compiled"
        if not res.get("ok") and not dry_run:
            res.setdefault("fallback_to_llm", True)

        if not dry_run:
            stats = rec.setdefault("stats", {"runs": 0, "successes": 0, "last_run_at": None, "avg_ms": 0})
            prev_runs = int(stats.get("runs", 0))
            stats["runs"] = prev_runs + 1
            if res.get("ok"):
                stats["successes"] = int(stats.get("successes", 0)) + 1
            stats["last_run_at"] = int(time.time())
            ms = int(res.get("ms", 0))
            stats["avg_ms"] = int(((int(stats.get("avg_ms", 0)) * prev_runs) + ms) / stats["runs"])
            path = self._path(rec["name"])
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)

        return res
