"""Run the Reflex MCP headless Event-Driven File-IPC daemon: `python -m reflex_mcp`."""

from __future__ import annotations

import asyncio

from .ipc_watcher import build_default_watcher


def main() -> int:
    watcher = build_default_watcher()
    try:
        asyncio.run(watcher.run_forever())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
