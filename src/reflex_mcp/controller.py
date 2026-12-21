"""MVC Controller coordinating 3-tier execution, batch pipelines, and event publication."""

from __future__ import annotations

import time
from collections.abc import Sequence

from .events import EventBus
from .executors import ActionExecutor
from .models import CommandRequest, CommandResult, ReflexEvent, ReflexEventType


class ReflexController:
    """Routes commands to the highest-priority capable executor (DIP / OCP)."""

    def __init__(self, executors: Sequence[ActionExecutor], event_bus: EventBus) -> None:
        self._executors = list(executors)
        self._bus = event_bus

    async def handle(self, req: CommandRequest) -> CommandResult:
        await self._bus.publish(
            ReflexEvent(
                event_type=ReflexEventType.COMMAND_RECEIVED,
                command_id=req.id,
                action=req.action,
            )
        )
        if req.action == "batch":
            return await self._handle_batch(req)

        for executor in self._executors:
            if executor.can_handle(req.action):
                await self._bus.publish(
                    ReflexEvent(
                        event_type=ReflexEventType.COMMAND_ROUTED,
                        command_id=req.id,
                        tier=executor.tier_name,
                        action=req.action,
                    )
                )
                result = await executor.execute(req)
                await self._bus.publish(
                    ReflexEvent(
                        event_type=(
                            ReflexEventType.COMMAND_EXECUTED
                            if result.ok
                            else ReflexEventType.COMMAND_FAILED
                        ),
                        command_id=req.id,
                        tier=result.tier,
                        action=req.action,
                        detail={"ms": result.duration_ms, "error": result.error},
                    )
                )
                return result

        err = f"Unknown action: '{req.action}'"
        await self._bus.publish(
            ReflexEvent(
                event_type=ReflexEventType.COMMAND_FAILED,
                command_id=req.id,
                action=req.action,
                detail={"error": err},
            )
        )
        return CommandResult(id=req.id, ok=False, tier="router", error=err)

    async def _handle_batch(self, req: CommandRequest) -> CommandResult:
        t0 = time.monotonic()
        steps = req.params.get("steps")
        stop_on_error = bool(req.params.get("stop_on_error", True))
        if not isinstance(steps, list) or not steps:
            return CommandResult(id=req.id, ok=False, tier="batch", error="'steps' must be a non-empty list")

        results = []
        all_ok = True
        for idx, step in enumerate(steps):
            sub_req = CommandRequest.from_dict({
                "id": f"{req.id}_{idx}",
                "action": step.get("action", ""),
                "params": step.get("params") or {},
            })
            sub_res = await self.handle(sub_req)
            results.append({"step": idx, "action": sub_req.action, **sub_res.to_dict()})
            if not sub_res.ok:
                all_ok = False
                if stop_on_error:
                    break

        return CommandResult(
            id=req.id,
            ok=all_ok,
            tier="batch",
            data={"steps": results},
            error=None if all_ok else "One or more batch steps failed",
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
