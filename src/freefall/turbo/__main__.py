"""Daemon entry point: `python -m freefall.turbo`."""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path

from .ipc_watcher import build_default_watcher


async def _run() -> None:
    watcher = build_default_watcher(Path.home() / ".freefall")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, watcher.request_stop)
        except NotImplementedError:
            pass
    await watcher.run_forever()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
