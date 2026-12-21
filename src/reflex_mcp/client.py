"""Zero-network CLI client for Freefall Turbo File-IPC (~30ms round-trip, zero popups)."""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any


def send_command(
    action: str,
    params: dict[str, Any] | None = None,
    base_dir: Path | None = None,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    env_home = os.environ.get("FREEFALL_HOME", "").strip()
    root = base_dir or (Path(env_home) if env_home else Path(os.environ.get("REFLEX_HOME") or os.environ.get("FREEFALL_HOME") or (Path.home() / ".reflex-mcp")))
    inbox = root / "inbox"
    outbox = root / "outbox"
    inbox.mkdir(parents=True, exist_ok=True)
    outbox.mkdir(parents=True, exist_ok=True)

    req_id = uuid.uuid4().hex[:12]
    payload = {
        "id": req_id,
        "action": action,
        "params": params or {},
        "created_at": time.time(),
        "timeout_s": timeout_s,
    }
    tmp = inbox / f".{req_id}.tmp"
    dest = inbox / f"{req_id}.json"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(dest)

    result_path = outbox / f"{req_id}.json"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if result_path.exists():
            text = result_path.read_text(encoding="utf-8")
            result_path.unlink(missing_ok=True)
            return json.loads(text)
        time.sleep(0.025)

    dest.unlink(missing_ok=True)
    return {"id": req_id, "ok": False, "tier": "client", "error": f"timeout waiting for turbo daemon ({timeout_s}s)"}


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("Usage: python -m reflex_mcp.client <action> [json_params]", file=sys.stderr)
        return 2
    action = args[0]
    params: dict[str, Any] = {}
    if len(args) >= 2:
        params = json.loads(args[1])
    res = send_command(action, params)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
