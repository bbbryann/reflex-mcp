"""Immutable domain models and events for Freefall Turbo Bridge (MVC Model / SRP)."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TurboEventType(str, Enum):
    DAEMON_STARTED = "daemon.started"
    DAEMON_STOPPED = "daemon.stopped"
    COMMAND_RECEIVED = "command.received"
    COMMAND_ROUTED = "command.routed"
    COMMAND_EXECUTED = "command.executed"
    COMMAND_FAILED = "command.failed"
    REFLEX_STEP_EXECUTED = "reflex.step_executed"
    HUMAN_YIELD_TRIGGERED = "reflex.human_yield"
    SKILL_REPLAYED = "skill.replayed"
    SKILL_FALLBACK = "skill.fallback"
    CDP_BATCH_EXECUTED = "cdp.batch_executed"


@dataclass(frozen=True, slots=True)
class TurboEvent:
    event_type: TurboEventType
    command_id: str | None = None
    tier: str | None = None
    action: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class UIElement:
    """Compact Accessibility UI element representation (~15 tokens per element)."""

    index: int
    role: str
    title: str
    x: int
    y: int
    w: int
    h: int
    value: str = ""
    enabled: bool = True

    def to_compact_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "i": self.index,
            "role": self.role,
            "title": self.title[:80],
            "cx": self.x + self.w // 2,
            "cy": self.y + self.h // 2,
        }
        if self.value:
            d["val"] = self.value[:60]
        if not self.enabled:
            d["enabled"] = False
        return d


@dataclass(frozen=True, slots=True)
class CommandRequest:
    """Incoming action request from File-IPC or CLI."""

    action: str
    params: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: float = field(default_factory=time.time)
    timeout_s: float = 25.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CommandRequest:
        action = str(raw.get("action", "")).strip()
        if not action:
            raise ValueError("Missing required field: 'action'")
        params = raw.get("params") or {}
        if not isinstance(params, dict):
            raise ValueError("'params' must be a JSON object")
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            action=action,
            params=params,
            created_at=float(raw.get("created_at") or time.time()),
            timeout_s=float(raw.get("timeout_s") or 25.0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "params": self.params,
            "created_at": self.created_at,
            "timeout_s": self.timeout_s,
        }


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Compact execution outcome returned to the external agent."""

    id: str
    ok: bool
    tier: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "ok": self.ok,
            "tier": self.tier,
            "ms": self.duration_ms,
        }
        if self.data:
            out["data"] = self.data
        if self.error:
            out["error"] = self.error
        return out
